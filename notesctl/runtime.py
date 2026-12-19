import os
import platform
import shutil
import sys
from pathlib import Path


DEFAULT_STORE_DIR = Path.home() / "Library/Group Containers/group.com.apple.notes"


def resolve_store_dir() -> Path:
    return Path(os.environ.get("NOTESCTL_STORE_DIR", DEFAULT_STORE_DIR)).expanduser()


def resolve_store_path() -> Path:
    override = os.environ.get("NOTESCTL_STORE_PATH")
    if override:
        return Path(override).expanduser()
    return resolve_store_dir() / "NoteStore.sqlite"


def resolve_binary_path(caller_file: str, binary_name: str, env_name: str) -> Path | None:
    override = os.environ.get(env_name)
    if override:
        return Path(override).expanduser()
    base = Path(caller_file).resolve().parent.parent
    candidates: list[Path] = []
    configured_bin = os.environ.get("NOTESCTL_BIN_DIR")
    if configured_bin:
        candidates.append(Path(configured_bin).expanduser() / binary_name)
    candidates.extend(
        [
            base / binary_name,
            Path(__file__).resolve().parent.parent / binary_name,
            Path.home() / "bin" / binary_name,
            Path.home() / ".local/bin" / binary_name,
        ]
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    found = shutil.which(binary_name)
    return Path(found) if found else None


def current_runner() -> dict:
    return {
        "executable": sys.executable,
        "argv0": sys.argv[0] if sys.argv else None,
        "platform": platform.platform(),
        "pythonVersion": platform.python_version(),
        "pid": os.getpid(),
    }


def notes_app_path() -> Path:
    return Path("/System/Applications/Notes.app")
