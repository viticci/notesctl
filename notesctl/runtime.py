import os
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


def private_folders() -> list[Path]:
    """Folders that can hold NotesCTL's own programs and settings files, in lookup order.

    The launcher sets both variables. The private folder comes first; the
    commands folder is second for a checkout's own bin/.
    """
    folders = [Path(value).expanduser() for name in ("NOTESCTL_LIB_DIR", "NOTESCTL_BIN_DIR") if (value := os.environ.get(name))]
    return [*folders, Path.home() / "Library/Application Support/NotesCTL/Client"]


def resolve_binary_path(caller_file: str, binary_name: str, env_name: str) -> Path | None:
    override = os.environ.get(env_name)
    if override:
        return Path(override).expanduser()
    base = Path(caller_file).resolve().parent.parent
    *configured, default = private_folders()
    package = Path(__file__).resolve().parent.parent
    candidates = [folder / binary_name for folder in (*configured, base, package, default)]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    found = shutil.which(binary_name)
    return Path(found) if found else None


def current_runner() -> dict:
    import platform

    return {
        "executable": sys.executable,
        "argv0": sys.argv[0] if sys.argv else None,
        "platform": platform.platform(),
        "pythonVersion": platform.python_version(),
        "pid": os.getpid(),
    }


def notes_app_path() -> Path:
    return Path("/System/Applications/Notes.app")
