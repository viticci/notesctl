"""Narrow client for the signed Full Disk Access Capability Host app."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .sealed_runtime import run_bundled_native


# The bundle identifier predates the folder rename and keeps existing grants.
APP_NAME = "NotesCTL Capability Host.app"
BUNDLE_ID = "net.macstories.notesctl.url-handler"
EXECUTABLE_NAME = "NotesCTL Capability Host"
LEGACY_EXECUTABLE_NAME = "NotesCTL URL Handler"
PERMISSION_TIMEOUT = 300


def _marker_value(name: str) -> Path | None:
    candidates: list[Path] = []
    configured_bin = os.environ.get("NOTESCTL_BIN_DIR")
    if configured_bin:
        candidates.append(Path(configured_bin).expanduser() / name)
    if sys.argv:
        candidates.append(Path(sys.argv[0]).resolve().parent / name)
    candidates.append(Path.home() / ".local/bin" / name)
    for marker in candidates:
        try:
            value = marker.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return Path(value).expanduser()
    return None


def app_path() -> Path:
    override = os.environ.get("NOTESCTL_CAPABILITY_HOST_APP")
    if override:
        return Path(override).expanduser()

    # Runtime-path manifests before the split used this key for the combined
    # URL/FDA app. A split install always supplies canonical Link Service
    # evidence, so the old key is a host path only when that evidence is absent.
    legacy = os.environ.get("NOTESCTL_URL_HANDLER_APP")
    split_evidence = bool(
        os.environ.get("NOTESCTL_LINK_SERVICE_APP")
        or _marker_value(".notesctl-link-service-app")
    )
    if legacy and not split_evidence:
        return Path(legacy).expanduser()
    marker = _marker_value(".notesctl-url-handler-app")
    if marker is not None:
        return marker
    return Path.home() / "Applications" / APP_NAME


def executable_path() -> Path:
    """Return the canonical executable, with an old-install diagnostic fallback."""

    executable_dir = app_path() / "Contents/MacOS"
    canonical = executable_dir / EXECUTABLE_NAME
    if canonical.is_file():
        return canonical
    legacy = executable_dir / LEGACY_EXECUTABLE_NAME
    if legacy.is_file():
        return legacy
    return canonical


def _permission_command(argument: str, *, timeout: int = PERMISSION_TIMEOUT) -> dict:
    executable = executable_path()
    unavailable = {
        "status": "error",
        "fullDiskAccess": "unknown",
        "automation": "unknown",
        "speechRecognition": "unknown",
        "automationTarget": "com.apple.Notes",
    }
    if not executable.is_file() or not os.access(executable, os.X_OK):
        return {**unavailable, "error": "capability_host_not_installed"}
    try:
        process = run_bundled_native(
            [str(executable), argument],
            expected_target="host-executable",
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**unavailable, "error": str(exc)}
    try:
        payload = json.loads(process.stdout)
    except json.JSONDecodeError:
        return {
            **unavailable,
            "error": (process.stderr or "invalid capability-host response").strip()[:500],
        }
    if not isinstance(payload, dict):
        return {**unavailable, "error": "invalid capability-host response"}
    payload["exitCode"] = process.returncode
    return payload


def choose_folders_available() -> bool:
    """macOS 27.3 lets Full Disk Access be limited to chosen folders."""
    import platform

    try:
        version = tuple(int(part) for part in platform.mac_ver()[0].split(".")[:2])
    except ValueError:
        return False
    return version >= (27, 3)


# Notes' own app container. macOS protects it like the Notes data folder
# (~/Library/Group Containers/group.com.apple.notes), but NotesCTL never reads
# it, so a grant that covers only the Notes folder can't open it.
SCOPE_CONTROL = Path.home() / "Library/Containers/com.apple.Notes"


def full_disk_access_scope() -> str | None:
    """How a host that can read Notes got that access.

    "full" is Full Disk Access (Bypass System Protections). "folders" is a
    macOS 27.3 Choose Folders grant without the control folder, normally just
    the Notes folder. None means the control folder is missing, so there's
    nothing to tell them apart by. macOS checks the calling app, so this means
    something only inside the Capability Host's process.
    """
    if not choose_folders_available():
        return "full"  # before 27.3, reading Notes data means Full Disk Access
    # stat needs no grant. os.path.exists, unlike Path.exists, returns False
    # instead of raising when a parent folder can't be searched.
    if not os.path.exists(SCOPE_CONTROL):
        return None
    return "full" if os.access(SCOPE_CONTROL, os.R_OK) else "folders"


def permission_status() -> dict:
    payload = _permission_command("--permission-status", timeout=5)
    if payload.get("fullDiskAccess") == "authorized":
        scope = full_disk_access_scope()
        if scope:
            payload["fullDiskAccessScope"] = scope
    return payload


def request_permission(kind: str) -> dict:
    arguments = {
        "automation": "--request-automation",
        "speechRecognition": "--request-speech-recognition",
    }
    try:
        argument = arguments[kind]
    except KeyError as exc:
        raise ValueError(f"unsupported permission: {kind}") from exc
    return _permission_command(argument)
