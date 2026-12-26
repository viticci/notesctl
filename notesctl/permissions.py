"""Capability Host permission guidance.

Prefers the compiled `notesctl-permissions` setup window: Permissions (a
draggable Full Disk Access tile and hosted Automation and Speech Recognition
requests), optionally AI Apps, then Done. It runs the installed `notesctl`
itself, so this module passes only paths. Falls back to opening System Settings
and copying the stable signed host path to the clipboard.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from .capability_host import app_path as capability_host_app_path
from .capability_host import choose_folders_available
from .runtime import resolve_binary_path

OPEN_TIMEOUT = 5

# On macOS 27.3 these stop at Privacy & Security, with the Full Disk Access row
# in view; no link form opens the list itself.
FULL_DISK_ACCESS_URLS = [
    "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_AllFiles",
    "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
]
# The only folder NotesCTL reads. A Choose Folders grant needs just this one.
NOTES_FOLDER = "~/Library/Group Containers/group.com.apple.notes"


def full_disk_access_steps() -> str:
    """One sentence on adding the host, naming both methods where macOS has them."""
    steps = (
        "In System Settings > Privacy & Security > Full Disk Access, click + and add "
        "NotesCTL Capability Host from ~/Applications."
    )
    if choose_folders_available():
        steps += (
            " If it's already listed, select it and click − first."
            f" Click Choose Folders, then + in its sheet, and pick {NOTES_FOLDER} to give it "
            "only your notes. Or click Bypass System Protections, OK for each item, and "
            "Turn On Full Disk Access for full access."
        )
    return steps


def notes_data_label(granted: bool | None, scope: str | None) -> str:
    """How the host reaches Notes' data, for doctor's one-line summary."""
    if granted is None:
        return "unknown"
    if not granted:
        return "no access"
    # Without Notes' app folder to check, the host can't tell the two apart.
    return {"folders": "Choose Folders (Notes folder)", "full": "Full Disk Access"}.get(scope, "yes")


def permissions_path():
    """The setup window. The installer names it for people, because the Dock shows its file name."""
    return resolve_binary_path(__file__, "NotesCTL Setup", "NOTESCTL_PERMISSIONS_PATH") or resolve_binary_path(
        __file__, "notesctl-permissions", "NOTESCTL_PERMISSIONS_PATH"
    )


def cli_path() -> Path | None:
    """Locate the installed `notesctl` launcher the setup window runs.

    Prefers the launcher running this command, then `NOTESCTL_BIN_DIR`, then
    `~/.local/bin`, then whatever `notesctl` is on PATH.
    """
    candidates: list[Path] = []
    if sys.argv and sys.argv[0]:
        running = Path(sys.argv[0]).resolve()
        if running.name == "notesctl":
            candidates.append(running)
    configured_bin = os.environ.get("NOTESCTL_BIN_DIR")
    if configured_bin:
        candidates.append(Path(configured_bin).expanduser() / "notesctl")
    candidates.append(Path.home() / ".local/bin/notesctl")
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("notesctl")
    return Path(found) if found else None


def _target_specs() -> list[list[str]]:
    return [
        [
            "NotesCTL Capability Host",
            str(capability_host_app_path()),
            "One stable signed app gives every local agent the complete NotesCTL CLI.",
        ],
    ]


def _launch_helper(*, ai_apps: bool = False) -> dict:
    """Open the setup window for the installed CLI and Capability Host.

    `ai_apps` adds the step that connects AI apps (used by `onboard`).
    """

    path = permissions_path()
    if not path or not path.exists():
        return {"status": "unavailable"}
    host = str(capability_host_app_path())
    args = [str(path), "--host", host]
    cli = cli_path()
    if cli:
        args.extend(["--cli", str(cli)])
    if ai_apps:
        args.append("--ai-apps")
    try:
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return {"status": "error", "message": str(exc)}
    return {
        "status": "ok",
        "opened": "notesctl-permissions",
        "helper": str(path),
        "capabilityHost": host,
        "permissionSteps": [
            "fullDiskAccess",
            "automation",
            "speechRecognition",
        ],
        "aiApps": ai_apps,
        "targets": [target_path for _, target_path, _ in _target_specs()],
    }


def _copy_to_clipboard(text: str) -> bool:
    try:
        proc = subprocess.run(["pbcopy"], input=text, text=True, timeout=OPEN_TIMEOUT)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def open_full_disk_access(*, ai_apps: bool = False) -> dict:
    helper_result = _launch_helper(ai_apps=ai_apps)
    if helper_result["status"] in {"ok", "error"}:
        return helper_result

    host_path = str(capability_host_app_path())
    copied = _copy_to_clipboard(host_path)
    errors = []
    for url in FULL_DISK_ACCESS_URLS:
        try:
            proc = subprocess.run(
                ["open", url],
                text=True,
                capture_output=True,
                timeout=OPEN_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            errors.append(f"open timed out after {OPEN_TIMEOUT}s for {url}")
            continue
        if proc.returncode == 0:
            return {
                "status": "ok",
                "opened": url,
                "clipboard": host_path if copied else None,
                "message": (
                    f"System Settings opened. {full_disk_access_steps()} Then run "
                    "'notesctl onboard' again for Automation and Speech Recognition."
                ),
            }
        errors.append((proc.stderr or proc.stdout or "").strip())
    return {
        "status": "error",
        "message": "; ".join(error for error in errors if error) or "Unable to open System Settings",
    }
