"""Launcher for the optional resilient-link onboarding app."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .paragraph_links import ParagraphLinkError
def helper_path() -> Path | None:
    override = os.environ.get("NOTESCTL_LINK_SETUP_PATH")
    if override:
        return Path(override).expanduser()

    bin_dir = Path(os.environ.get("NOTESCTL_BIN_DIR", Path.home() / ".local/bin")).expanduser()
    marker = bin_dir / ".notesctl-link-setup-app"
    if marker.is_file():
        try:
            app = Path(marker.read_text(encoding="utf-8").strip()).expanduser()
            executable = app / "Contents/MacOS/NotesCTL Resilient Links"
            if executable.is_file():
                return executable
        except OSError:
            pass

    app_dir = Path(os.environ.get("NOTESCTL_APP_DIR", Path.home() / "Applications")).expanduser()
    executable = app_dir / "NotesCTL Resilient Links.app/Contents/MacOS/NotesCTL Resilient Links"
    return executable if executable.is_file() else None


def launch(*, wait: bool = True) -> dict:
    helper = helper_path()
    if not helper or not helper.is_file():
        raise ParagraphLinkError("resilient-link setup app is not installed; run ./install.sh")
    cli_path = Path(sys.argv[0]).resolve()
    args = [str(helper), "--cli", str(cli_path)]
    try:
        if wait:
            proc = subprocess.run(args, timeout=None, check=False)
            return {
                "status": "completed" if proc.returncode == 0 else "cancelled",
                "exitCode": proc.returncode,
            }
        subprocess.Popen(args, start_new_session=True)
        return {"status": "opened", "helper": str(helper)}
    except OSError as exc:
        raise ParagraphLinkError(f"could not open resilient-link setup: {exc}") from exc
