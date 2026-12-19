"""Portable sidecar assets for standalone HTML exports."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from urllib.parse import quote

from .html_export import HTMLAsset
from .output_capabilities import (
    OutputDirectory,
    OutputExistsError,
    bounded_output_name,
    resolve_output_directory,
    resolve_output_file,
    safe_export_name,
)


class HTMLSidecarWriter:
    """Copy renderer assets into one direct or descriptor-backed directory."""

    def __init__(self, output: str, assets_dir: str | None = None) -> None:
        output_target = resolve_output_file(output)
        if output_target is not None:
            try:
                output_display = output_target.display_path
            finally:
                output_target.close()
            hosted_output = True
        else:
            output_display = os.path.abspath(os.path.expanduser(output))
            hosted_output = False

        self.output_path = Path(output_display)
        default_name = f"{self.output_path.stem}.assets"

        target = (
            resolve_output_directory(assets_dir)
            if assets_dir is not None
            else None
        )
        if target is not None:
            if target.tree:
                child = target.child(default_name)
                target.close()
                target = child
            self.directory = target
        else:
            if hosted_output:
                raise ValueError(
                    "hosted non-embedded HTML export requires an asset directory capability"
                )
            destination = (
                Path(assets_dir).expanduser().absolute()
                if assets_dir is not None
                else self.output_path.parent / default_name
            )
            self.directory = _open_direct_directory(
                destination,
                create_parents=assets_dir is not None,
            )

        self._reserved: set[str] = set()
        self._closed = False

    def resolve(self, asset: HTMLAsset) -> str:
        """Materialize one asset and return its relative, percent-encoded URL."""

        raw_name = _safe_asset_name(asset.filename)
        while True:
            name = self._unused_name(raw_name)
            try:
                if asset.source_path is not None:
                    written = self.directory.write_file(
                        name,
                        source=asset.source_path,
                        reserve=False,
                        replace_existing=False,
                    )
                else:
                    written = self.directory.write_file(
                        name,
                        content=asset.content,
                        reserve=False,
                        replace_existing=False,
                    )
                break
            except (FileExistsError, OutputExistsError):
                # Hosted publication is no-clobber. Retry if another writer
                # wins the name after the initial collision check.
                continue
        relative = os.path.relpath(
            written,
            start=str(self.output_path.parent),
        ).replace(os.sep, "/")
        return quote(relative, safe="/._~-")

    def close(self) -> None:
        if self._closed:
            return
        self.directory.close()
        self._closed = True

    def __enter__(self) -> HTMLSidecarWriter:
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        # Outputs remain on failure; cleanup must not delete another writer's
        # replacement of a shared asset or directory.
        self.close()

    def _unused_name(self, raw_name: str) -> str:
        source = Path(raw_name)
        stem = source.stem or "attachment"
        suffix = source.suffix
        candidate = raw_name
        counter = 2
        while candidate in self._reserved or _file_exists(self.directory, candidate):
            candidate = bounded_output_name(f"{stem}-{counter}{suffix}")
            counter += 1
        self._reserved.add(candidate)
        return candidate


def _safe_asset_name(raw_name: str) -> str:
    # A backslash is a separator here, as in templates: keep its last part.
    return safe_export_name(str(raw_name).replace("\\", "/"))


def _open_direct_directory(
    path: Path,
    *,
    create_parents: bool,
) -> OutputDirectory:
    absolute = Path(os.path.abspath(path))
    existed = absolute.exists() or absolute.is_symlink()
    if not existed:
        absolute.mkdir(parents=create_parents, exist_ok=False)
    info = os.lstat(absolute)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(
            f"HTML asset directory {str(absolute)!r} must be a non-symlink directory"
        )
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(absolute, flags)
    opened = os.fstat(descriptor)
    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
        os.close(descriptor)
        raise ValueError("HTML asset directory changed while it was opened")
    return OutputDirectory(
        descriptor,
        str(absolute),
        tree=False,
    )


def _file_exists(directory: OutputDirectory, name: str) -> bool:
    descriptor = directory._open_destination_directory(create=True)
    try:
        try:
            os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True
    finally:
        os.close(descriptor)
