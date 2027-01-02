"""Durable user preferences for NotesCTL.

Preferences are a small, closed set of typed keys stored as flat JSON in
``~/Library/Application Support/NotesCTL/preferences.json``. The file is
written atomically with mode 0600, and every read is validated: an unknown,
malformed, or out-of-range entry falls back to its built-in default instead of
failing a command. Preferences never hold secrets.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


PREFERENCES_VERSION = 1
PREFERENCES_LIMIT = 64 * 1024

TAILNET_AUTO_SERVE = "tailnet.auto-serve"
TAILNET_EDITOR_PORT = "tailnet.editor-port"
MCP_RUN_WRITES = "mcp.run-writes"
MCP_RICH_LINKS = "mcp.rich-links"
MCP_WIDGET = "mcp.widget"
MCP_INSTALLED_CLIENTS = "mcp.installed-clients"
MCP_ATTACH_ROOTS = "mcp.attach-roots"

_TRUE = {"true", "1", "yes", "on", "enabled"}
_FALSE = {"false", "0", "no", "off", "disabled"}
_STRING_LIST_LIMIT = 64


class PreferenceError(ValueError):
    """A preference name or value was rejected."""

    def __init__(self, message: str, *, code: str = "invalid_preference"):
        super().__init__(message)
        self.code = code

    def to_json(self) -> dict:
        return {"status": "error", "code": self.code, "message": str(self)}


@dataclass(frozen=True)
class PreferenceKey:
    name: str
    kind: str
    default: bool | int | str | tuple[str, ...]
    summary: str
    choices: tuple[str, ...] = ()  # the accepted values of a "choice" key


KEYS: tuple[PreferenceKey, ...] = (
    PreferenceKey(
        TAILNET_AUTO_SERVE,
        "bool",
        False,
        "Keep the template editor and the link resolver published on your tailnet",
    ),
    PreferenceKey(
        TAILNET_EDITOR_PORT,
        "port",
        9392,
        "Tailnet HTTPS port for the template editor",
    ),
    PreferenceKey(
        MCP_RUN_WRITES,
        "bool",
        False,
        "Let the notesctl_run MCP tool execute write commands (dedicated tools are always available)",
    ),
    PreferenceKey(
        MCP_RICH_LINKS,
        "bool",
        False,
        "Let MCP tools write rich link cards, which make this Mac download the linked page",
    ),
    PreferenceKey(
        MCP_WIDGET,
        "choice",
        "full",
        "full, compact, or off: the result widget in AI apps",
        choices=("full", "compact", "off"),
    ),
    PreferenceKey(
        MCP_INSTALLED_CLIENTS,
        "string-list",
        (),
        "AI apps NotesCTL last connected as an MCP server",
    ),
    PreferenceKey(
        MCP_ATTACH_ROOTS,
        "string-list",
        ("~/Desktop", "~/Documents", "~/Downloads"),
        "Folders on this Mac whose files the MCP attachment tools may read (mac_path)",
    ),
)

_BY_NAME = {key.name: key for key in KEYS}


def path() -> Path:
    override = os.environ.get("NOTESCTL_PREFERENCES")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/Application Support/NotesCTL/preferences.json"


def key_for(name: str) -> PreferenceKey:
    key = _BY_NAME.get(name)
    if key is None:
        known = ", ".join(sorted(_BY_NAME))
        raise PreferenceError(f"unknown preference '{name}'; known preferences: {known}", code="unknown_preference")
    return key


def _valid_value(key: PreferenceKey, value: object) -> bool | int | str | list[str] | None:
    """Return ``value`` when it matches the key's type, else ``None``."""

    if key.kind == "bool":
        return value if type(value) is bool else None
    if key.kind == "port":
        # A stored 443 for the editor (saved before it was refused) reads as unset.
        if type(value) is int and 1 <= value <= 65535 and not (key.name == TAILNET_EDITOR_PORT and value == 443):
            return value
        return None
    if key.kind == "choice":
        return value if type(value) is str and value in key.choices else None
    if key.kind == "string-list":
        if isinstance(value, tuple):
            value = list(value)
        if not isinstance(value, list) or len(value) > _STRING_LIST_LIMIT:
            return None
        cleaned: list[str] = []
        for item in value:
            if type(item) is not str or not item or "\x00" in item or "\n" in item:
                return None
            if item not in cleaned:
                cleaned.append(item)
        return cleaned
    return None


def _expected_text(key: PreferenceKey) -> str:
    if key.kind == "bool":
        return "true or false"
    if key.kind == "port":
        return "a port between 1 and 65535"
    if key.kind == "choice":
        return f"{', '.join(key.choices[:-1])}, or {key.choices[-1]}"
    noun = "folders" if key.name == MCP_ATTACH_ROOTS else "client ids"
    return f"a JSON array or comma-separated list of {noun}"


def parse_value(name: str, raw: object) -> bool | int | str | list[str]:
    """Convert a CLI-supplied value into the stored type for ``name``."""

    key = key_for(name)
    if key.kind == "string-list":
        if isinstance(raw, (list, tuple)):
            candidate: object = list(raw)
        elif isinstance(raw, str):
            text = raw.strip()
            if not text:
                candidate = []
            elif text.startswith("["):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise PreferenceError(f"{name} takes {_expected_text(key)}, not '{raw}'") from exc
                candidate = parsed
            else:
                candidate = [part.strip() for part in text.split(",") if part.strip()]
        else:
            candidate = raw
        validated = _valid_value(key, candidate)
        if validated is None:
            raise PreferenceError(f"{name} takes {_expected_text(key)}, not '{raw}'")
        return validated
    if key.kind == "choice":
        candidate = raw.strip().lower() if isinstance(raw, str) else raw
    elif isinstance(raw, str):
        text = raw.strip()
        if key.kind == "bool":
            if text.lower() in _TRUE:
                return True
            if text.lower() in _FALSE:
                return False
            raise PreferenceError(f"{name} takes true or false, not '{raw}'")
        try:
            candidate = int(text, 10)
        except ValueError:
            raise PreferenceError(f"{name} takes a port between 1 and 65535, not '{raw}'") from None
    else:
        candidate = raw
    if key.name == TAILNET_EDITOR_PORT and type(candidate) is int and candidate == 443:
        # On 443 the editor shares https://<mac>.ts.net with every path mount
        # there (the MCP endpoint, other apps), and any of their pages could
        # read the editor's stored token.
        raise PreferenceError(
            f"{name} cannot be 443: the editor needs a port of its own on the tailnet"
        )
    validated = _valid_value(key, candidate)
    if validated is None:
        raise PreferenceError(f"{name} takes {_expected_text(key)}, not '{raw}'")
    return validated


def _stored() -> dict:
    """Read the file and keep only well-formed, known entries."""

    try:
        raw = path().read_bytes()
        if len(raw) > PREFERENCES_LIMIT:
            return {}
        payload = json.loads(raw.decode("utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != PREFERENCES_VERSION:
        return {}
    stored: dict = {}
    for key in KEYS:
        if key.name not in payload:
            continue
        validated = _valid_value(key, payload[key.name])
        if validated is not None:
            stored[key.name] = validated
    return stored


def _default_value(key: PreferenceKey) -> bool | int | str | list[str]:
    if key.kind == "string-list":
        return list(key.default)
    return key.default  # type: ignore[return-value]


def read() -> dict:
    """Return every preference, with defaults filled in."""

    stored = _stored()
    return {key.name: stored.get(key.name, _default_value(key)) for key in KEYS}


def get(name: str) -> bool | int | str | list[str]:
    return read()[key_for(name).name]


def describe() -> list[dict]:
    """Report each preference with its value, default, and origin."""

    stored = _stored()
    return [
        {
            "name": key.name,
            "value": stored.get(key.name, _default_value(key)),
            "default": _default_value(key),
            "source": "file" if key.name in stored else "default",
            "summary": key.summary,
        }
        for key in KEYS
    ]


def mcp_installed_clients() -> list[str]:
    from .mcp.clients import current_client_id

    value = get(MCP_INSTALLED_CLIENTS)
    return list(dict.fromkeys(map(current_client_id, value))) if isinstance(value, list) else []


def add_mcp_client(client_id: str) -> None:
    if not client_id or type(client_id) is not str:
        raise PreferenceError("MCP client id must be a non-empty string")
    current = mcp_installed_clients()
    if client_id in current:
        return
    set_value(MCP_INSTALLED_CLIENTS, current + [client_id])


def remove_mcp_client(client_id: str) -> None:
    current = mcp_installed_clients()
    if client_id not in current:
        return
    remaining = [item for item in current if item != client_id]
    set_value(MCP_INSTALLED_CLIENTS, remaining)


def _write(stored: dict) -> None:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {"version": PREFERENCES_VERSION, **{name: stored[name] for name in sorted(stored)}}
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
    if len(encoded) > PREFERENCES_LIMIT:
        raise PreferenceError("preferences exceed their safety limit")
    fd, temporary = tempfile.mkstemp(prefix=".preferences.", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def set_value(name: str, raw: object) -> dict:
    key = key_for(name)
    value = parse_value(name, raw)
    stored = _stored()
    previous = stored.get(key.name, _default_value(key))
    stored[key.name] = value
    _write(stored)
    return {
        "status": "ok",
        "name": key.name,
        "value": value,
        "previous": previous,
        "changed": previous != value,
    }


def unset(name: str) -> dict:
    key = key_for(name)
    stored = _stored()
    previous = stored.pop(key.name, None)
    _write(stored)
    default = _default_value(key)
    return {
        "status": "ok",
        "name": key.name,
        "value": default,
        "previous": default if previous is None else previous,
        "changed": previous is not None,
    }
