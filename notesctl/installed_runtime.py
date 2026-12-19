"""Load paths pinned by the source installer for this NotesCTL installation."""

from __future__ import annotations

import json
import os
from pathlib import Path


RUNTIME_PATHS_FILENAME = ".notesctl-runtime-paths.json"
RUNTIME_PATHS_VERSION = 3
LEGACY_RUNTIME_PATHS_VERSIONS = frozenset({1})
RUNTIME_PATHS_LIMIT = 64 * 1024
RUNTIME_PATH_KEYS = frozenset(
    {
        "NOTESCTL_EDITOR_ACTIVE_MARKER",
        "NOTESCTL_EDITOR_LAUNCH_AGENT",
        "NOTESCTL_CAPABILITY_HOST_APP",
        "NOTESCTL_LINK_SERVICE_APP",
        "NOTESCTL_PREFERENCES",
        "NOTESCTL_READ_BROKER_LAUNCH_AGENT",
        "NOTESCTL_READ_BROKER_SOCKET",
        "NOTESCTL_LINK_SETUP_PATH",
        "NOTESCTL_RESILIENT_LINKS_CONFIG",
        "NOTESCTL_RESOLVER_ACTIVE_MARKER",
        "NOTESCTL_RESOLVER_LAUNCH_AGENT",
        "NOTESCTL_URL_HANDLER_APP",
    }
)


def configure_installed_runtime(bin_dir: Path) -> dict[str, str]:
    """Apply valid installer-pinned paths without replacing explicit overrides."""
    manifest = Path(bin_dir) / RUNTIME_PATHS_FILENAME
    try:
        if manifest.stat().st_size > RUNTIME_PATHS_LIMIT:
            return {}
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (
        FileNotFoundError,
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        RecursionError,
    ):
        return {}
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload["version"]
        not in {RUNTIME_PATHS_VERSION, *LEGACY_RUNTIME_PATHS_VERSIONS}
    ):
        return {}
    paths = payload.get("paths")
    if not isinstance(paths, dict):
        return {}

    configured: dict[str, str] = {}
    for key in RUNTIME_PATH_KEYS:
        value = paths.get(key)
        if not isinstance(value, str) or not value or len(value) > 4096 or "\0" in value:
            continue
        path = Path(value).expanduser()
        if not path.is_absolute():
            continue
        pinned = str(path)
        os.environ.setdefault(key, pinned)
        configured[key] = os.environ[key]
    return configured
