"""Safe persistence for user-created Markdown export templates."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .template_codec import (
    MAX_TEMPLATE_BYTES,
    TemplateStoreError,
    read_template_bytes,
)
from .template_schema import STANDARD_TEMPLATE_NAME, TemplateValidationError, validate_template


NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TEMPLATE_DIR_ENV = "NOTESCTL_TEMPLATE_DIR"
RESERVED_TEMPLATE_NAMES = frozenset({STANDARD_TEMPLATE_NAME})


def default_template_dir() -> Path:
    override = os.environ.get(TEMPLATE_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library" / "Application Support" / "NotesCTL" / "templates"


def validate_template_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise TemplateStoreError(
            "template name must match [a-z0-9][a-z0-9_-]{0,63}",
            code="invalid_template_name",
        )
    return name


def validate_mutable_template_name(name: str) -> str:
    validate_template_name(name)
    if name in RESERVED_TEMPLATE_NAMES:
        raise TemplateStoreError(
            f"{name} is built in and cannot be saved or deleted",
            code="reserved_template_name",
        )
    return name


class TemplateStore:
    def __init__(self, directory: str | Path | None = None):
        self.directory = Path(directory).expanduser() if directory is not None else default_template_dir()

    def _assert_safe_directory_root(self) -> bool:
        path = self.directory
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise TemplateStoreError(f"cannot inspect template directory: {exc}") from exc
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise TemplateStoreError("template directory must be a real directory, not a symlink")
        return True

    def _ensure_directory(self) -> Path:
        path = self.directory
        if not self._assert_safe_directory_root():
            path.mkdir(parents=True, mode=0o700)
        try:
            path.chmod(0o700)
        except OSError as exc:
            raise TemplateStoreError(f"cannot secure template directory: {exc}") from exc
        return path

    def path_for(self, name: str) -> Path:
        validate_template_name(name)
        return self.directory / f"{name}.json"

    @staticmethod
    def _assert_regular_file(path: Path) -> os.stat_result:
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise TemplateStoreError(f"template not found: {path.stem}", code="template_not_found") from exc
        except OSError as exc:
            raise TemplateStoreError(f"cannot inspect template {path.name}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise TemplateStoreError(
                f"template is not a regular file: {path.name}",
                code="unsafe_template_file",
            )
        return info

    def load(self, name: str) -> dict[str, Any]:
        self._assert_safe_directory_root()
        path = self.path_for(name)
        info = self._assert_regular_file(path)
        if info.st_size > MAX_TEMPLATE_BYTES:
            raise TemplateStoreError(
                f"template {name!r} exceeds the {MAX_TEMPLATE_BYTES}-byte limit",
                code="template_too_large",
            )
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise TemplateStoreError(f"cannot read template {name!r}: {exc}") from exc
        return read_template_bytes(data, label=f"template {name!r}")

    def save(self, name: str, template: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        validate_mutable_template_name(name)
        validate_template(template)
        try:
            encoded = (json.dumps(template, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise TemplateStoreError(f"template cannot be serialized: {exc}", code="invalid_template") from exc
        if len(encoded) > MAX_TEMPLATE_BYTES:
            raise TemplateStoreError(
                f"template exceeds the {MAX_TEMPLATE_BYTES}-byte limit",
                code="template_too_large",
            )

        directory = self._ensure_directory()
        destination = self.path_for(name)
        existed = destination.exists() or destination.is_symlink()
        if existed:
            self._assert_regular_file(destination)
            if not force:
                raise TemplateStoreError(
                    f"template already exists: {name}; pass --force to replace it",
                    code="template_exists",
                )

        fd = -1
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=directory)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=True) as handle:
                fd = -1
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            if force:
                os.replace(temporary, destination)
                temporary = None
            else:
                # Publish without replacing a template another request created
                # after the initial check. The staged inode already has 0600.
                try:
                    os.link(temporary, destination)
                except FileExistsError as exc:
                    raise TemplateStoreError(
                        f"template already exists: {name}; pass --force to replace it",
                        code="template_exists",
                    ) from exc
        except OSError as exc:
            raise TemplateStoreError(f"cannot save template {name!r}: {exc}") from exc
        finally:
            if fd >= 0:
                os.close(fd)
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

        return {
            "status": "updated" if existed else "created",
            "name": name,
            "path": str(destination.resolve()),
            "schemaVersion": template.get("schemaVersion"),
        }

    def delete(self, name: str) -> dict[str, Any]:
        validate_mutable_template_name(name)
        self._assert_safe_directory_root()
        path = self.path_for(name)
        self._assert_regular_file(path)
        try:
            path.unlink()
        except OSError as exc:
            raise TemplateStoreError(f"cannot delete template {name!r}: {exc}") from exc
        return {"status": "deleted", "name": name, "path": str(path.absolute())}

    def list(self) -> list[dict[str, Any]]:
        if not self._assert_safe_directory_root():
            return []
        directory = self._ensure_directory()
        items: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.json"), key=lambda item: item.name):
            name = path.stem
            if not NAME_RE.fullmatch(name) or name in RESERVED_TEMPLATE_NAMES:
                continue
            try:
                info = self._assert_regular_file(path)
                template = self.load(name)
            except (TemplateStoreError, TemplateValidationError):
                # Corrupt or unsafe entries never become trusted list results.
                continue
            items.append(
                {
                    "name": name,
                    "description": template.get("description") or "",
                    "schemaVersion": template.get("schemaVersion"),
                    "modified": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                    "path": str(path.resolve()),
                }
            )
        return items
