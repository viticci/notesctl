"""Shared launchd plumbing for NotesCTL's per-user background services.

Both background services — the paragraph-link resolver and the template editor
— are user LaunchAgents kept alive by launchd while a marker file exists. This
module owns the launchctl calls so their lifecycles stay identical.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import tempfile
import time
from pathlib import Path


# How long bootstrap waits for a booted-out job to leave launchd.
BOOTOUT_WAIT_SECONDS = 5.0


class LaunchAgentError(RuntimeError):
    """A LaunchAgent could not be started or stopped."""


def domain() -> str:
    return f"gui/{os.getuid()}"


def _job_record(label: str) -> str | None:
    """Return launchd's printed record of the job with this label, if it has one."""

    try:
        proc = subprocess.run(
            ["/bin/launchctl", "print", f"{domain()}/{label}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, str):
        return None
    return proc.stdout


def _owns(record: str, label: str, plist: Path) -> bool:
    try:
        payload = plistlib.loads(plist.read_bytes())
    except Exception:
        # A damaged plist means "not loaded". plistlib raises more than
        # InvalidFileException for one: ExpatError for truncated XML, and
        # ValueError, LookupError, or IndexError for other damage.
        return False
    if not isinstance(payload, dict):
        return False
    arguments = payload.get("ProgramArguments")
    if (
        payload.get("Label") != label
        or not isinstance(arguments, list)
        or not arguments
        or not isinstance(arguments[0], str)
    ):
        return False
    # Whole lines, not substrings: a side-by-side copy can use a longer path
    # that starts with this one. launchd prints "path = <plist>", and the
    # program both as "program = <path>" and as its own line under arguments.
    lines = {line.strip() for line in record.splitlines()}
    return f"path = {plist}" in lines and (f"program = {arguments[0]}" in lines or arguments[0] in lines)


def record_watches(record: str, path: Path) -> bool:
    """Whether a launchd record names this existing file, however its path is spelled.

    A job's KeepAlive marker appears in the record as `"<absolute path>" =>
    true`. Two installations can reach one file through a symlinked folder or
    another capitalization, so files are compared, not their paths. A file
    that does not exist is watched by no one that removing it could hurt.
    """

    for found in re.findall(r'^\s*"?(/[^"\n]+?)"?\s*=>', record, re.MULTILINE):
        try:
            if os.path.samefile(found, path):
                return True
        except OSError:
            continue
    return False


def is_loaded(label: str, plist: Path) -> bool:
    """Report whether launchd runs the agent this installation owns.

    A label alone is not enough: another copy of NotesCTL could own the same
    label. The installed plist and its program must both appear in the
    launchctl record.
    """

    record = _job_record(label)
    return record is not None and _owns(record, label, plist)


def foreign_record(label: str, plist: Path) -> str | None:
    """Return launchd's record of a job with this label that another installation loaded.

    None means the label is free or this installation's plist owns it. Teardown
    reads the record to leave the other installation's job, route, and the
    marker file that job watches alone.
    """

    record = _job_record(label)
    if record is None or _owns(record, label, plist):
        return None
    return record


def bootout(label: str) -> None:
    """Stop an agent. Best effort: teardown must never raise."""

    try:
        subprocess.run(
            ["/bin/launchctl", "bootout", f"{domain()}/{label}"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _job_listed(label: str) -> bool:
    return _job_record(label) is not None


def bootstrap(label: str, plist: Path) -> None:
    """Restart an agent from its installed plist."""

    if not plist.is_file():
        raise LaunchAgentError(f"{label} LaunchAgent is not installed; run ./install.sh")
    bootout(label)
    # launchd can keep listing the old job just after bootout returns, and a
    # bootstrap in that window fails with an I/O error. install.sh waits the
    # same way before it reloads a job.
    deadline = time.monotonic() + BOOTOUT_WAIT_SECONDS
    while _job_listed(label) and time.monotonic() < deadline:
        time.sleep(0.1)
    try:
        proc = subprocess.run(
            ["/bin/launchctl", "bootstrap", domain(), str(plist)],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaunchAgentError(f"could not start {label}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "launchctl bootstrap failed").strip()
        raise LaunchAgentError(f"could not start {label}: {detail}")


def write_marker(path: Path, active: bool) -> None:
    """Create or remove the PathState marker that keeps an agent alive."""

    if not active:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("active\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
