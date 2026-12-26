"""Inspect the split Capability Host and ``notesctl://`` Link Service apps."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
from pathlib import Path

from . import capability_host

CAPABILITY_HOST_BUNDLE_ID = capability_host.BUNDLE_ID
LINK_SERVICE_APP_NAME = "NotesCTL Link Service.app"
LINK_SERVICE_BUNDLE_ID = "net.macstories.notesctl.link-service"
LINK_SERVICE_EXECUTABLE_NAME = "NotesCTL Link Service"
LINK_RUNTIME_FILENAME = "link-runtime.json"
# Version 2 stores paths relative to the folder that holds the apps, so one
# signed bundle works in every account (a sealed bundle cannot be patched).
LINK_RUNTIME_VERSION = 2
LINK_RUNTIME_LIMIT = 64 * 1024


def _info_plist(app: Path) -> dict:
    path = app / "Contents/Info.plist"
    if not path.is_file():
        return {}
    try:
        payload = plistlib.loads(path.read_bytes())
    except Exception:
        # plistlib raises ExpatError, ValueError, and others for a damaged
        # file; a probe reports it as unreadable instead of crashing.
        return {}
    return payload if isinstance(payload, dict) else {}


def _bundle_identifier(app: Path) -> str | None:
    value = _info_plist(app).get("CFBundleIdentifier")
    return value if isinstance(value, str) else None


def runtime_metadata_path(app: Path, value: object) -> Path | None:
    """Resolve a path from sealed runtime metadata, relative to the app's folder."""

    if not isinstance(value, str) or not value or "\0" in value:
        return None
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    return app.parent / relative


def _link_runtime_status(app: Path, executable: Path) -> dict:
    path = app / "Contents/Resources" / LINK_RUNTIME_FILENAME
    payload: dict = {}
    error = None
    try:
        if path.stat().st_size > LINK_RUNTIME_LIMIT:
            raise ValueError("link runtime metadata exceeds its safety limit")
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("link runtime metadata is not an object")
        payload = loaded
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        RecursionError,
        ValueError,
    ) as exc:
        error = str(exc)
    ready = bool(
        type(payload.get("version")) is int
        and payload.get("version") == LINK_RUNTIME_VERSION
        and payload.get("role") == "unprivileged-link-service"
        and payload.get("archiveSection") == "__TEXT,__nctl_pyz"
        and payload.get("bundleIdentifier") == LINK_SERVICE_BUNDLE_ID
        and runtime_metadata_path(app, payload.get("resolverExecutable")) == executable
        and payload.get("unprivileged") is True
    )
    return {
        "path": str(path),
        "exists": path.is_file(),
        "ready": ready,
        "version": payload.get("version"),
        "role": payload.get("role"),
        "archiveSection": payload.get("archiveSection"),
        "bundleIdentifier": payload.get("bundleIdentifier"),
        "resolverExecutable": payload.get("resolverExecutable"),
        "unprivileged": payload.get("unprivileged"),
        "error": error,
    }


def capability_host_app_path() -> Path:
    """Return the stable FDA/Automation/Speech permission target."""

    return capability_host.app_path()


def app_path() -> Path:
    """Return the unprivileged Link Service that owns ``notesctl://``."""

    override = os.environ.get("NOTESCTL_LINK_SERVICE_APP")
    if override:
        return Path(override).expanduser()
    marker = capability_host._marker_value(".notesctl-link-service-app")
    if marker is not None:
        return marker

    # New runtime manifests retain this historical alias but point it at the
    # Link Service. Distinguish them from old manifests through the canonical
    # host key or the Link Service bundle identity.
    legacy = os.environ.get("NOTESCTL_URL_HANDLER_APP")
    if legacy:
        legacy_path = Path(legacy).expanduser()
        if (
            os.environ.get("NOTESCTL_CAPABILITY_HOST_APP")
            or _bundle_identifier(legacy_path) == LINK_SERVICE_BUNDLE_ID
        ):
            return legacy_path
    return Path.home() / "Applications" / LINK_SERVICE_APP_NAME


def scheme_handler(scheme: str) -> Path | None:
    """The app macOS opens for ``scheme://`` links, or None when it knows of none. Opens nothing.

    ``open -Ra <app>`` cannot answer this: it succeeds even for an app that does not exist.
    Raises OSError or subprocess.SubprocessError when macOS does not answer.
    """

    script = (
        'ObjC.import("AppKit"); function run(argv) {'
        " const app = $.NSWorkspace.sharedWorkspace.URLForApplicationToOpenURL($.NSURL.URLWithString(argv[0]));"
        ' return app.isNil() ? "" : ObjC.unwrap(app.path); }'
    )
    answer = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", script, f"{scheme}://"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout.strip()
    return Path(answer) if answer else None


def status() -> dict:
    app = app_path()
    executable = app / "Contents/MacOS" / LINK_SERVICE_EXECUTABLE_NAME
    payload = _info_plist(app)
    schemes = []
    for entry in payload.get("CFBundleURLTypes", []) if isinstance(payload, dict) else []:
        if isinstance(entry, dict):
            schemes.extend(str(value) for value in entry.get("CFBundleURLSchemes", []))
    registered: bool | None = False  # None: macOS did not answer, which is not a broken link service.
    registration_error = None
    if app.is_dir():
        try:
            handler = scheme_handler("notesctl")
            registered = handler is not None and _bundle_identifier(handler) == LINK_SERVICE_BUNDLE_ID
            if not registered:
                registration_error = f"macOS opens notesctl:// links with {handler or 'no app'}"
        except (OSError, subprocess.SubprocessError) as exc:
            registered = None
            registration_error = f"could not ask macOS which app opens notesctl:// links ({type(exc).__name__})"
    scheme_declared = "notesctl" in schemes
    identity_ready = payload.get("CFBundleIdentifier") == LINK_SERVICE_BUNDLE_ID
    executable_ready = executable.is_file() and os.access(executable, os.X_OK)
    runtime = _link_runtime_status(app, executable)
    url_ownership = {
        "scheme": "notesctl",
        "role": "link-service",
        "appPath": str(app),
        "bundleIdentifier": payload.get("CFBundleIdentifier"),
        "declared": scheme_declared,
        "registered": registered,
        "ready": bool(identity_ready and scheme_declared and registered is not False),
    }
    healthy = bool(
        app.is_dir()
        and executable_ready
        and identity_ready
        and runtime["ready"]
        and scheme_declared
        and registered is not False
    )
    return {
        "status": "ok" if healthy else "error",
        "available": healthy,
        "name": "NotesCTL Link Service",
        "role": "link-service",
        "unprivileged": runtime.get("unprivileged") is True,
        "appPath": str(app),
        "bundleIdentifier": payload.get("CFBundleIdentifier"),
        "expectedBundleIdentifier": LINK_SERVICE_BUNDLE_ID,
        "schemes": schemes,
        "executable": str(executable),
        "executableReady": executable_ready,
        "resolverExecutable": str(executable),
        "resolverExecutableReady": executable_ready,
        "runtime": runtime,
        "urlOwnership": url_ownership,
        "registered": registered,
        "registrationError": registration_error,
    }


def capability_host_status() -> dict:
    """Inspect the stable permission-bearing app without probing protected data."""

    app = capability_host_app_path()
    executable = capability_host.executable_path()
    bundle_identifier = _bundle_identifier(app)
    executable_ready = executable.is_file() and os.access(executable, os.X_OK)
    identity_ready = bundle_identifier == CAPABILITY_HOST_BUNDLE_ID
    return {
        "name": "NotesCTL Capability Host",
        "role": "capability-host",
        "appPath": str(app),
        "bundleIdentifier": bundle_identifier,
        "expectedBundleIdentifier": CAPABILITY_HOST_BUNDLE_ID,
        "executable": str(executable),
        "executableReady": executable_ready,
        "installed": app.is_dir() and executable_ready,
        "identityReady": identity_ready,
        "permissionTarget": True,
    }
