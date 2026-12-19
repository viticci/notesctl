"""Caller-authorized output destinations for the signed Capability Host.

The unprivileged CLI opens exact output files itself.  For directories it opens
the directory and creates a request-unique proof file inside it.  The host
validates both descriptors and the proof file's identity before it lets the
protected child write anything.  The protected child never resolves or opens a
caller-supplied destination path; paths in this module are display labels only.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Never
from urllib.parse import quote

from .host_capabilities import CapabilityBundle, CapabilityError


OUTPUT_CAPABILITY_ENV = "NOTESCTL_HOST_OUTPUT_CAPABILITIES"
OUTPUT_CAPABILITY_PREFIX = "notesctl-output-capability:"
HOST_ACTIVE_ENV = "NOTESCTL_CAPABILITY_HOST_ACTIVE"
MAX_OUTPUT_CAPABILITIES = 8
MAX_OUTPUT_PATH_BYTES = 16 * 1024
MAX_OUTPUT_NAME_BYTES = 255
MAX_OUTPUT_COMPONENTS = 16
MAX_OUTPUT_FILES = 4096
_DIRECTORY_PROOF_PREFIX = ".notesctl-write-proof-"
_DIRECTORY_JOURNAL_PREFIX = ".notesctl-output-journal-"
_TEMPORARY_PREFIX = ".notesctl-output-"
# fclonefileat flag from <sys/clonefile.h>: do not follow a symlink at the destination.
_CLONE_NOFOLLOW = 0x0001
_DISPLAY_ROOT = "/__notesctl_output__"
_MAX_OUTPUT_JOURNAL_BYTES = 24 * 1024 * 1024
_RENAME_EXCL = 0x00000004
_RENAME_NOREPLACE = 0x00000001
_PUBLICATION_MARKER_XATTR = b"com.macstories.notesctl.output-receipt"


class OutputTransformationTooLarge(CapabilityError):
    """A receipt substitution would exceed the broker output budget."""


class OutputExistsError(ValueError):
    """A hosted create-only exact output already exists."""

    code = "output_exists"


def _descriptor_access(fd: int) -> str:
    mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
    if mode == os.O_RDONLY:
        return "read"
    if mode == os.O_WRONLY:
        return "write"
    if mode == os.O_RDWR:
        return "readwrite"
    raise CapabilityError("output capability has an unsupported access mode")


def _absolute_display_path(value: str) -> str:
    # An empty value would resolve to the working directory; refuse it.
    if not value:
        raise ValueError("output path is empty")
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        expanded = os.path.join(os.getcwd(), expanded)
    absolute = os.path.abspath(expanded)
    if not absolute or "\0" in absolute:
        raise ValueError("output path is invalid")
    if len(os.fsencode(absolute)) > MAX_OUTPUT_PATH_BYTES:
        raise ValueError("output path exceeds the supported size")
    return absolute


def _safe_component(value: str, *, label: str = "output filename") -> str:
    if (
        not isinstance(value, str)
        or value in {"", ".", ".."}
        or "\0" in value
        or "/" in value
        or "\\" in value
        or len(os.fsencode(value)) > MAX_OUTPUT_NAME_BYTES
    ):
        raise CapabilityError(f"{label} must be one safe path component")
    return value


# Bidirectional-text controls can disguise a name's real extension.
_BIDI_CONTROLS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


def safe_export_name(raw_name: str, *, fallback: str = "attachment") -> str:
    """Turn a stored attachment name into one harmless file name.

    Keeps the last ``/`` component, replaces ``\\``, control and bidi
    characters with ``_``, and strips leading dots, dashes and spaces so a
    name such as ``.zshenv`` is not exported as a dotfile. Too-long names are
    shortened. Attachment exports and HTML sidecar assets use it.
    """

    name = str(raw_name).rsplit("/", 1)[-1]
    name = "".join(
        "_"
        if character == "\\"
        or character in _BIDI_CONTROLS
        or unicodedata.category(character) == "Cc"
        else character
        for character in name
    )
    name = name.lstrip(". -").rstrip()
    return bounded_output_name(name or fallback)


def bounded_output_name(name: str) -> str:
    """Shorten ``name`` to fit one name component, keeping its extension."""

    if len(os.fsencode(name)) <= MAX_OUTPUT_NAME_BYTES:
        return name
    source = Path(name)
    suffix = source.suffix
    if len(os.fsencode(suffix)) > 32:
        suffix = ""
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()[:12]
    budget = MAX_OUTPUT_NAME_BYTES - len(os.fsencode(f"-{digest}{suffix}"))
    stem = source.stem
    while stem and len(os.fsencode(stem)) > budget:
        stem = stem[:-1]
    return f"{stem or 'asset'}-{digest}{suffix}"


def numbered_output_name(name: str, counter: int) -> str:
    """Return ``name`` numbered for a collision (``a.png`` to ``a-2.png``), within one name component."""

    stem, suffix = os.path.splitext(name)
    if len(os.fsencode(suffix)) > 32:
        stem, suffix = name, ""
    tail = f"-{counter}{suffix}"
    budget = MAX_OUTPUT_NAME_BYTES - len(os.fsencode(tail))
    while stem and len(os.fsencode(stem)) > budget:
        stem = stem[:-1]
    return f"{stem or 'asset'}{tail}"


def _base_components(value: Any) -> tuple[str, ...]:
    """Validate a tree root's place below the exact output's folder."""

    if not isinstance(value, str) or not value:
        raise CapabilityError("output directory base is malformed")
    components = tuple(value.split("/"))
    if len(components) > MAX_OUTPUT_COMPONENTS:
        raise CapabilityError("output directory base has too many path components")
    for component in components:
        _safe_component(component, label="output directory base component")
    return components


def _path_identity(path: str) -> tuple[int, int] | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _directory_open_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )


def _rename_directory_no_replace(
    source: str,
    destination: str,
    *,
    directory_fd: int,
) -> None:
    """Publish one owned directory without replacing an existing name."""

    libc = ctypes.CDLL(None, use_errno=True)
    source_bytes = os.fsencode(source)
    destination_bytes = os.fsencode(destination)
    if sys.platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        flags = _RENAME_EXCL
    else:
        rename = getattr(libc, "renameat2", None)
        flags = _RENAME_NOREPLACE
    if rename is None:
        raise CapabilityError(
            "this platform cannot safely publish a hosted output directory"
        )
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
    if (
        rename(
            directory_fd,
            source_bytes,
            directory_fd,
            destination_bytes,
            flags,
        )
        == 0
    ):
        return
    error = ctypes.get_errno()
    if error in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(error, os.strerror(error), destination)
    raise OSError(error, os.strerror(error), destination)


def _set_descriptor_xattr(descriptor: int, name: bytes, value: bytes) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    setter = getattr(libc, "fsetxattr", None)
    if setter is None:
        raise CapabilityError(
            "this platform cannot safely identify a hosted output publication"
        )
    setter.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    setter.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(value)
    if setter(descriptor, name, buffer, len(value), 0, 0) == 0:
        return
    error = ctypes.get_errno()
    raise OSError(error, os.strerror(error))


def _descriptor_xattr_matches(descriptor: int, name: bytes, value: bytes) -> bool:
    libc = ctypes.CDLL(None, use_errno=True)
    getter = getattr(libc, "fgetxattr", None)
    if getter is None:
        return False
    getter.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    getter.restype = ctypes.c_ssize_t
    buffer = ctypes.create_string_buffer(len(value))
    size = getter(descriptor, name, buffer, len(value), 0, 0)
    return size == len(value) and buffer.raw[:size] == value


def _remove_descriptor_xattr(descriptor: int, name: bytes) -> bool:
    libc = ctypes.CDLL(None, use_errno=True)
    remover = getattr(libc, "fremovexattr", None)
    if remover is None:
        return False
    remover.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    remover.restype = ctypes.c_int
    return remover(descriptor, name, 0) == 0


def _clone_file_no_replace(
    source_fd: int,
    directory_fd: int,
    destination: str,
) -> tuple[int, int]:
    """Atomically publish one descriptor-backed file without path source lookup.

    CLONE_NOFOLLOW makes a symlink planted at the destination name fail with
    EEXIST instead of creating the file wherever that link points.
    """

    libc = ctypes.CDLL(None, use_errno=True)
    clone = getattr(libc, "fclonefileat", None)
    if sys.platform != "darwin" or clone is None:
        raise CapabilityError(
            "this platform cannot safely publish a hosted output file"
        )
    clone.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint32,
    ]
    clone.restype = ctypes.c_int
    marker = secrets.token_bytes(32)
    destination_fd = -1
    published_identity: tuple[int, int] | None = None
    try:
        try:
            _set_descriptor_xattr(source_fd, _PUBLICATION_MARKER_XATTR, marker)
        except OSError as exc:
            raise CapabilityError(
                "the destination filesystem cannot safely identify a hosted output publication"
            ) from exc
        if clone(source_fd, directory_fd, os.fsencode(destination), _CLONE_NOFOLLOW) != 0:
            error = ctypes.get_errno()
            if error in {errno.EEXIST, errno.ENOTEMPTY}:
                raise FileExistsError(error, os.strerror(error), destination)
            if error in {errno.ENOTSUP, errno.EXDEV}:
                raise CapabilityError(
                    "the destination filesystem does not support safe hosted output publication"
                )
            raise OSError(error, os.strerror(error), destination)
        try:
            destination_fd = os.open(
                destination,
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise CapabilityError("output destination changed during commit") from exc
        published = os.fstat(destination_fd)
        if not stat.S_ISREG(published.st_mode) or not _descriptor_xattr_matches(
            destination_fd,
            _PUBLICATION_MARKER_XATTR,
            marker,
        ):
            raise CapabilityError("output destination changed during commit")
        published_identity = (published.st_dev, published.st_ino)
        if not _remove_descriptor_xattr(
            destination_fd,
            _PUBLICATION_MARKER_XATTR,
        ):
            raise CapabilityError(
                "output publication identity marker could not be removed"
            )
        os.fsync(destination_fd)
        try:
            current = os.stat(
                destination,
                dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except OSError as exc:
            raise CapabilityError("output destination changed during commit") from exc
        if (
            not stat.S_ISREG(current.st_mode)
            or (current.st_dev, current.st_ino) != published_identity
        ):
            raise CapabilityError("output destination changed during commit")
        return published_identity
    finally:
        if destination_fd >= 0:
            os.close(destination_fd)
        _remove_descriptor_xattr(source_fd, _PUBLICATION_MARKER_XATTR)


def _create_owned_directory(
    directory_fd: int,
    name: str,
) -> tuple[int, tuple[int, int]]:
    """Create and publish a request-owned child directory with no clobber."""

    temporary = f"{_TEMPORARY_PREFIX}directory-{secrets.token_hex(16)}"
    os.mkdir(temporary, 0o777, dir_fd=directory_fd)
    descriptor = -1
    identity: tuple[int, int] | None = None
    published = False
    try:
        descriptor = os.open(temporary, _directory_open_flags(), dir_fd=directory_fd)
        info = os.fstat(descriptor)
        if not stat.S_ISDIR(info.st_mode):
            raise CapabilityError("output directory staging inode is invalid")
        identity = (info.st_dev, info.st_ino)
        _rename_directory_no_replace(
            temporary,
            name,
            directory_fd=directory_fd,
        )
        published = True
        visible = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(visible.st_mode)
            or (visible.st_dev, visible.st_ino) != identity
        ):
            raise CapabilityError("output directory changed while it was created")
        return descriptor, identity
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        if not published:
            try:
                os.rmdir(temporary, dir_fd=directory_fd)
            except OSError:
                pass
        raise


def _create_directory_tree(
    path: str,
    *,
    must_create_leaf: bool = False,
) -> list[dict[str, Any]]:
    absolute = os.path.abspath(path)
    components = Path(absolute).parts[1:]
    created: list[dict[str, Any]] = []
    current_fd = os.open(os.sep, _directory_open_flags())
    current_path = os.sep
    try:
        for index, component in enumerate(components):
            candidate = os.path.join(current_path, component)
            try:
                child = os.open(
                    component,
                    _directory_open_flags(),
                    dir_fd=current_fd,
                )
                if must_create_leaf and index == len(components) - 1:
                    os.close(child)
                    raise OutputExistsError(
                        f"hosted output directory {candidate!r} already exists"
                    )
            except FileNotFoundError:
                try:
                    child, identity = _create_owned_directory(
                        current_fd,
                        component,
                    )
                except FileExistsError as exc:
                    raise ValueError(
                        f"output directory {candidate!r} appeared while it was created"
                    ) from exc
                except OSError as exc:
                    raise ValueError(
                        f"could not create output directory {candidate!r}: "
                        f"{exc.strerror or exc}"
                    ) from exc
                created.append(
                    {
                        "path": candidate,
                        "device": identity[0],
                        "inode": identity[1],
                    }
                )
            except OSError as exc:
                raise ValueError(
                    f"output directory {candidate!r} is unsafe"
                ) from exc
            os.close(current_fd)
            current_fd = child
            current_path = candidate
    except BaseException:
        os.close(current_fd)
        raise
    os.close(current_fd)
    return created


def _open_parent_directory(path: str, *, display: str) -> int:
    try:
        descriptor = os.open(path, _directory_open_flags())
    except OSError as exc:
        raise ValueError(f"could not open output directory {display!r}: {exc}") from exc
    info = os.fstat(descriptor)
    if not stat.S_ISDIR(info.st_mode):
        os.close(descriptor)
        raise ValueError(f"output directory {display!r} is unsafe")
    return descriptor


def _open_output_file(
    path: str,
    *,
    create_parents: bool,
) -> tuple[int, int, str]:
    display_parent = os.path.dirname(path) or os.curdir
    # The output name is the destination; its parent may be a stable alias
    # such as /tmp -> /private/tmp or a user symlink such as ~/Dropbox. Open or
    # create the resolved directory, as directory outputs already do. The
    # output name itself is still never followed.
    parent = os.path.realpath(display_parent)
    created_paths: list[dict[str, Any]] = []
    if create_parents:
        try:
            os.lstat(parent)
        except FileNotFoundError:
            created_paths = _create_directory_tree(
                parent,
                must_create_leaf=True,
            )
    parent_fd = _open_parent_directory(parent, display=display_parent)
    if created_paths and created_paths[-1]["path"] == parent:
        parent_info = os.fstat(parent_fd)
        if (parent_info.st_dev, parent_info.st_ino) != (
            created_paths[-1]["device"],
            created_paths[-1]["inode"],
        ):
            os.close(parent_fd)
            raise ValueError(
                f"output directory {display_parent!r} changed while it was opened"
            )
    output_name = os.path.basename(path)
    try:
        try:
            before = os.stat(output_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            before = None
        except OSError as exc:
            raise ValueError(f"could not inspect output file {path!r}: {exc}") from exc
        if before is not None:
            raise OutputExistsError(
                f"hosted output {path!r} already exists; choose a new path or remove it first"
            )
        staging_name = f"{_TEMPORARY_PREFIX}{secrets.token_hex(16)}"
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os.open(staging_name, flags, 0o666, dir_fd=parent_fd)
        except OSError as exc:
            raise ValueError(
                f"could not create a staging file beside output {path!r}: {exc}"
            ) from exc
        try:
            os.unlink(staging_name, dir_fd=parent_fd)
        except OSError as exc:
            os.close(descriptor)
            raise ValueError(
                f"could not privatize the staging file beside output {path!r}: {exc}"
            ) from exc
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"output staging file for {path!r} must be regular")
        if _descriptor_access(descriptor) not in {"write", "readwrite"}:
            raise ValueError(f"output staging file for {path!r} is not writable")
        os.fchmod(
            descriptor,
            stat.S_IMODE(opened.st_mode) | stat.S_IRUSR | stat.S_IWUSR,
        )
        return descriptor, parent_fd, parent
    except BaseException:
        if "descriptor" in locals() and descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        os.close(parent_fd)
        raise


def _transport_metadata(bundle: CapabilityBundle, capability_id: str) -> dict[str, Any]:
    return next(item for item in bundle.metadata if item["id"] == capability_id)


def _open_below_resolved_parent(path: str, base: tuple[str, ...]) -> tuple[int, str]:
    """Open ``path``, resolving only the folder above its ``base`` components.

    That folder is an exact output file's parent and may be an alias such as
    /tmp. Each ``base`` component is opened with O_NOFOLLOW through the one
    above it, so a symlinked asset folder is refused like any destination.
    """

    parent = path
    for component in reversed(base):
        if os.path.basename(parent) != component:
            raise CapabilityError("output directory base does not match its path")
        parent = os.path.dirname(parent)
    parent = os.path.realpath(parent)
    try:
        descriptor = os.open(parent, _directory_open_flags())
    except OSError as exc:
        raise ValueError(f"could not open output directory {path!r}: {exc}") from exc
    for component in base:
        try:
            child = os.open(component, _directory_open_flags(), dir_fd=descriptor)
        except OSError as exc:
            os.close(descriptor)
            raise ValueError(f"output directory {path!r} must be a non-symlink directory: {exc}") from exc
        os.close(descriptor)
        descriptor = child
    return descriptor, os.path.join(parent, *base)


def _open_output_directory(
    path: str,
    *,
    create: bool,
    resolve: bool = False,
    base: tuple[str, ...] = (),
) -> tuple[int, str]:
    # A missing destination may sit below a stable system alias such as
    # /tmp -> /private/tmp or /var -> /private/var. Resolve only in that case
    # so the descriptor walk does not reject a symlinked ancestor. An existing
    # symlink at the destination itself remains forbidden below. ``resolve``
    # is only for an exact output file's parent and the existing ``base``
    # folders below it, which must not be symlinks.
    if resolve:
        return _open_below_resolved_parent(path, base)
    try:
        os.lstat(path)
    except FileNotFoundError:
        access_path = os.path.realpath(path)
    else:
        access_path = path
    created_paths: list[dict[str, Any]] = []
    if create:
        try:
            os.lstat(access_path)
        except FileNotFoundError:
            created_paths = _create_directory_tree(
                access_path,
                must_create_leaf=True,
            )
    try:
        before = os.lstat(access_path)
    except OSError as exc:
        raise ValueError(f"could not inspect output directory {path!r}: {exc}") from exc
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise ValueError(f"output directory {path!r} must be a non-symlink directory")
    try:
        descriptor = os.open(access_path, _directory_open_flags())
    except OSError as exc:
        raise ValueError(f"could not open output directory {path!r}: {exc}") from exc
    opened = os.fstat(descriptor)
    if not stat.S_ISDIR(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
        os.close(descriptor)
        raise ValueError(f"output directory {path!r} changed while it was opened")
    if created_paths and created_paths[-1]["path"] == os.path.abspath(access_path):
        if (opened.st_dev, opened.st_ino) != (
            created_paths[-1]["device"],
            created_paths[-1]["inode"],
        ):
            os.close(descriptor)
            raise ValueError(f"output directory {path!r} changed while it was opened")
    return descriptor, access_path


def authorize_output_file(
    bundle: CapabilityBundle,
    value: str,
    *,
    create_parents: bool,
    substitute: bool = False,
) -> tuple[str, str]:
    """Open one exact output file and return its opaque URI plus display path."""

    if any(item.get("kind") == "file" for item in bundle.output_receipts):
        raise CapabilityError(
            "hosted output supports only one exact output file per request"
        )
    display_path = _absolute_display_path(value)
    descriptor, parent_fd, parent_path = _open_output_file(
        display_path,
        create_parents=create_parents,
    )
    try:
        capability_id = bundle.add(descriptor, kind="file", access="readwrite")
    except BaseException:
        os.close(descriptor)
        os.close(parent_fd)
        raise
    metadata = _transport_metadata(bundle, capability_id)
    output_name = _safe_component(
        os.path.basename(display_path),
        label="output filename",
    )
    bundle.output_metadata.append(
        {
            "id": capability_id,
            "kind": "file",
            "name": output_name,
            "device": metadata["device"],
            "inode": metadata["inode"],
        }
    )
    bundle.output_receipts.append(
        {
            "id": capability_id,
            "kind": "file",
            "displayPath": display_path,
            "placeholder": f"{_DISPLAY_ROOT}/{capability_id}/{output_name}",
            "stagingDevice": metadata["device"],
            "stagingInode": metadata["inode"],
            "stagingFd": descriptor,
            "parentFd": parent_fd,
            "parentPath": parent_path,
            "parentDevice": os.fstat(parent_fd).st_dev,
            "parentInode": os.fstat(parent_fd).st_ino,
            "outputName": output_name,
            "substitute": bool(substitute),
        }
    )
    return OUTPUT_CAPABILITY_PREFIX + capability_id, display_path


def authorize_output_directory(
    bundle: CapabilityBundle,
    value: str,
    *,
    create: bool = True,
    tree: bool = False,
    resolve: bool = False,
    base: str = "",
) -> tuple[str, str]:
    """Open a directory and attach an unprivileged write-authority proof.

    ``resolve`` is for an exact output file's parent, which may itself be an
    alias such as /tmp; it is opened like that file's resolved parent while
    receipts keep the caller's spelling. A chosen destination that is a
    symlink is still refused.

    ``base`` is a tree root's relative path below the exact output's folder,
    so the host can map asset paths it derives from that folder onto this
    narrower root.
    """

    base_components: tuple[str, ...] = ()
    if base:
        if not tree:
            raise CapabilityError("only a tree output directory has a base")
        base_components = _base_components(base)
    display_path = _absolute_display_path(value)
    directory_fd, directory_path = _open_output_directory(
        display_path,
        create=create,
        resolve=resolve,
        base=base_components,
    )
    proof_name = f"{_DIRECTORY_PROOF_PREFIX}{secrets.token_hex(16)}"
    journal_name = f"{_DIRECTORY_JOURNAL_PREFIX}{secrets.token_hex(16)}"
    private_flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    proof_fd = -1
    journal_fd = -1
    try:
        proof_fd = os.open(proof_name, private_flags, 0o600, dir_fd=directory_fd)
        proof_payload = secrets.token_bytes(32)
        if os.write(proof_fd, proof_payload) != len(proof_payload):
            raise ValueError(f"could not prove write access to output directory {display_path!r}")
        os.fsync(proof_fd)
        os.lseek(proof_fd, 0, os.SEEK_SET)
        journal_fd = os.open(
            journal_name,
            private_flags,
            0o600,
            dir_fd=directory_fd,
        )
        os.fsync(journal_fd)
        directory_id = bundle.add(directory_fd, kind="directory", access="read")
        proof_id = bundle.add(proof_fd, kind="file", access="readwrite")
        journal_id = bundle.add(journal_fd, kind="file", access="readwrite")
    except BaseException:
        if proof_fd >= 0:
            os.close(proof_fd)
        if journal_fd >= 0:
            os.close(journal_fd)
        os.close(directory_fd)
        raise
    os.close(proof_fd)
    # Keep caller-owned directory and journal descriptors until finalization.
    directory_metadata = _transport_metadata(bundle, directory_id)
    proof_metadata = _transport_metadata(bundle, proof_id)
    journal_metadata = _transport_metadata(bundle, journal_id)
    claim: dict[str, Any] = {
        "id": directory_id,
        "kind": "directory",
        "tree": bool(tree),
        "proofId": proof_id,
        "proofName": proof_name,
        "journalId": journal_id,
        "journalName": journal_name,
        "device": directory_metadata["device"],
        "inode": directory_metadata["inode"],
        "proofDevice": proof_metadata["device"],
        "proofInode": proof_metadata["inode"],
        "journalDevice": journal_metadata["device"],
        "journalInode": journal_metadata["inode"],
    }
    if base:
        claim["base"] = base
    bundle.output_metadata.append(claim)
    bundle.output_receipts.append(
        {
            "id": directory_id,
            "kind": "directory",
            "displayPath": display_path,
            "directoryPath": directory_path,
            "device": directory_metadata["device"],
            "inode": directory_metadata["inode"],
            "proofName": proof_name,
            "proofDevice": proof_metadata["device"],
            "proofInode": proof_metadata["inode"],
            "journalName": journal_name,
            "journalDevice": journal_metadata["device"],
            "journalInode": journal_metadata["inode"],
            "journalFd": journal_fd,
            "directoryFd": directory_fd,
        }
    )
    return OUTPUT_CAPABILITY_PREFIX + directory_id, display_path


def link_output_file_parent(
    bundle: CapabilityBundle,
    file_token: str,
    directory_token: str,
) -> None:
    """Give an exact output file the same opaque parent as an asset tree."""

    file_id = file_token.removeprefix(OUTPUT_CAPABILITY_PREFIX)
    directory_id = directory_token.removeprefix(OUTPUT_CAPABILITY_PREFIX)
    file_claim = next(
        item
        for item in bundle.output_metadata
        if item["id"] == file_id and item["kind"] == "file"
    )
    if not any(
        item["id"] == directory_id and item["kind"] == "directory"
        for item in bundle.output_metadata
    ):
        raise CapabilityError("output parent directory capability is missing")
    file_claim["parentId"] = directory_id
    receipt = next(
        item
        for item in bundle.output_receipts
        if item["id"] == file_id and item["kind"] == "file"
    )
    receipt["placeholder"] = (
        f"{_DISPLAY_ROOT}/{directory_id}/{file_claim['name']}"
    )


def validate_output_metadata(value: Any, bundle: CapabilityBundle) -> list[dict[str, Any]]:
    """Validate caller output claims and consume each directory proof file."""

    if not isinstance(value, list) or len(value) > MAX_OUTPUT_CAPABILITIES:
        raise CapabilityError("output capability metadata is malformed")
    transport = {item["id"]: item for item in bundle.metadata}
    validated: list[dict[str, Any]] = []
    used: set[str] = set()
    parent_ids: set[str] = set()
    for item in value:
        common = {"id", "kind", "device", "inode"}
        if not isinstance(item, dict) or not common.issubset(item):
            raise CapabilityError("output capability metadata is malformed")
        capability_id = item["id"]
        kind = item["kind"]
        if (
            not isinstance(capability_id, str)
            or capability_id in used
            or kind not in {"file", "directory"}
            or type(item["device"]) is not int
            or type(item["inode"]) is not int
        ):
            raise CapabilityError("output capability metadata is malformed")
        descriptor = bundle.descriptors.get(capability_id)
        descriptor_metadata = transport.get(capability_id)
        if descriptor is None or descriptor_metadata is None:
            raise CapabilityError("output capability descriptor is missing")
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) != (item["device"], item["inode"]):
            raise CapabilityError("output capability identity does not match")
        if kind == "file":
            if (
                frozenset(item)
                not in {
                    frozenset(common | {"name"}),
                    frozenset(common | {"name", "parentId"}),
                }
                or descriptor_metadata["kind"] != "file"
                or not stat.S_ISREG(info.st_mode)
            ):
                raise CapabilityError("output file capability has the wrong type")
            _safe_component(item["name"], label="output filename")
            if "parentId" in item:
                if not isinstance(item["parentId"], str):
                    raise CapabilityError("output file parent capability is malformed")
                parent_ids.add(item["parentId"])
            if descriptor_metadata["access"] not in {"write", "readwrite"} or _descriptor_access(descriptor) not in {"write", "readwrite"}:
                raise CapabilityError("output file capability is not writable")
            validated.append({**item, "fd": descriptor, "tree": False})
            used.add(capability_id)
            continue

        directory_keys = common | {
            "tree",
            "proofId",
            "proofName",
            "proofDevice",
            "proofInode",
            "journalId",
            "journalName",
            "journalDevice",
            "journalInode",
        }
        if (
            set(item) not in (directory_keys, directory_keys | {"base"})
            or descriptor_metadata["kind"] != "directory"
            or not stat.S_ISDIR(info.st_mode)
        ):
            raise CapabilityError("output directory capability has the wrong type")
        if type(item["tree"]) is not bool:
            raise CapabilityError("output directory capability metadata is malformed")
        if "base" in item:
            if not item["tree"]:
                raise CapabilityError("output directory capability metadata is malformed")
            _base_components(item["base"])
        proof_id = item["proofId"]
        proof_name = _safe_component(item["proofName"], label="output directory proof name")
        journal_id = item["journalId"]
        journal_name = _safe_component(
            item["journalName"],
            label="output directory journal name",
        )
        proof_fd = bundle.descriptors.get(proof_id)
        journal_fd = bundle.descriptors.get(journal_id)
        proof_transport = transport.get(proof_id)
        journal_transport = transport.get(journal_id)
        if (
            not isinstance(proof_id, str)
            or proof_id in used
            or proof_id == capability_id
            or proof_fd is None
            or proof_transport is None
            or proof_transport["kind"] != "file"
            or proof_transport["access"] != "readwrite"
            or type(item["proofDevice"]) is not int
            or type(item["proofInode"]) is not int
        ):
            raise CapabilityError("output directory proof is malformed")
        if (
            not isinstance(journal_id, str)
            or journal_id in used
            or journal_id in {capability_id, proof_id}
            or journal_fd is None
            or journal_transport is None
            or journal_transport["kind"] != "file"
            or journal_transport["access"] != "readwrite"
            or type(item["journalDevice"]) is not int
            or type(item["journalInode"]) is not int
        ):
            raise CapabilityError("output directory journal is malformed")
        proof_info = os.fstat(proof_fd)
        if (
            not stat.S_ISREG(proof_info.st_mode)
            or _descriptor_access(proof_fd) != "readwrite"
            or (proof_info.st_dev, proof_info.st_ino) != (item["proofDevice"], item["proofInode"])
        ):
            raise CapabilityError("output directory proof identity or access does not match")
        journal_info = os.fstat(journal_fd)
        if (
            not stat.S_ISREG(journal_info.st_mode)
            or _descriptor_access(journal_fd) != "readwrite"
            or (journal_info.st_dev, journal_info.st_ino)
            != (item["journalDevice"], item["journalInode"])
        ):
            raise CapabilityError(
                "output directory journal identity or access does not match"
            )
        opened_proof = os.open(
            proof_name,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            dir_fd=descriptor,
        )
        try:
            opened_info = os.fstat(opened_proof)
            if not stat.S_ISREG(opened_info.st_mode) or (opened_info.st_dev, opened_info.st_ino) != (proof_info.st_dev, proof_info.st_ino):
                raise CapabilityError("output directory proof is not inside the authorized directory")
            os.unlink(proof_name, dir_fd=descriptor)
        finally:
            os.close(opened_proof)
        opened_journal = os.open(
            journal_name,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=descriptor,
        )
        try:
            opened_info = os.fstat(opened_journal)
            if (
                not stat.S_ISREG(opened_info.st_mode)
                or (opened_info.st_dev, opened_info.st_ino)
                != (journal_info.st_dev, journal_info.st_ino)
            ):
                raise CapabilityError(
                    "output directory journal is not inside the authorized directory"
                )
            os.unlink(journal_name, dir_fd=descriptor)
        finally:
            os.close(opened_journal)
        validated.append({**item, "fd": descriptor, "journalFd": journal_fd})
        used.update({capability_id, proof_id, journal_id})
    directory_ids = {
        item["id"] for item in validated if item["kind"] == "directory"
    }
    if not parent_ids.issubset(directory_ids):
        raise CapabilityError("output file parent capability is missing or invalid")
    return validated


def output_environment(metadata: list[dict[str, Any]]) -> str:
    mapping: dict[str, dict[str, Any]] = {}
    for item in metadata:
        claim = {
            "fd": item["fd"],
            "kind": item["kind"],
            "displayPath": (
                f"{_DISPLAY_ROOT}/{item.get('parentId', item['id'])}/{item['name']}"
                if item["kind"] == "file"
                else f"{_DISPLAY_ROOT}/{item['id']}"
            ),
            "tree": item.get("tree", False),
            "device": item["device"],
            "inode": item["inode"],
        }
        if item["kind"] == "directory":
            claim.update(
                {
                    "journalFd": item["journalFd"],
                    "journalDevice": item["journalDevice"],
                    "journalInode": item["journalInode"],
                }
            )
            if "base" in item:
                claim["base"] = item["base"]
        mapping[item["id"]] = claim
    return json.dumps(mapping, sort_keys=True, separators=(",", ":"))


def _output_mapping() -> dict[str, dict[str, Any]]:
    raw = os.environ.get(OUTPUT_CAPABILITY_ENV, "")
    try:
        value = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, RecursionError) as exc:
        raise CapabilityError("host output capability environment is malformed") from exc
    if not isinstance(value, dict) or len(value) > MAX_OUTPUT_CAPABILITIES:
        raise CapabilityError("host output capability environment is malformed")
    result: dict[str, dict[str, Any]] = {}
    used_fds: set[int] = set()
    for capability_id, item in value.items():
        if not isinstance(item, dict) or item.get("kind") not in {
            "file",
            "directory",
        }:
            raise CapabilityError("host output capability environment is malformed")
        expected_keys = {"fd", "kind", "displayPath", "tree", "device", "inode"}
        if item["kind"] == "directory":
            expected_keys |= {"journalFd", "journalDevice", "journalInode"}
            if "base" in item:
                expected_keys.add("base")
                if item.get("tree") is not True:
                    raise CapabilityError("host output capability environment is malformed")
                _base_components(item["base"])
        if (
            not isinstance(capability_id, str)
            or set(item) != expected_keys
            or type(item["fd"]) is not int
            or item["fd"] < 0
            or item["fd"] in used_fds
            or item["kind"] not in {"file", "directory"}
            or not isinstance(item["displayPath"], str)
            or not os.path.isabs(item["displayPath"])
            or "\0" in item["displayPath"]
            or type(item["tree"]) is not bool
            or type(item["device"]) is not int
            or type(item["inode"]) is not int
        ):
            raise CapabilityError("host output capability environment is malformed")
        info = os.fstat(item["fd"])
        expected_mode = stat.S_ISREG if item["kind"] == "file" else stat.S_ISDIR
        if not expected_mode(info.st_mode) or (info.st_dev, info.st_ino) != (item["device"], item["inode"]):
            raise CapabilityError("host output capability identity or type does not match")
        if item["kind"] == "file" and _descriptor_access(item["fd"]) not in {"write", "readwrite"}:
            raise CapabilityError("host output file capability is not writable")
        if item["kind"] == "directory":
            journal_fd = item["journalFd"]
            if (
                type(journal_fd) is not int
                or journal_fd < 0
                or journal_fd in used_fds
                or journal_fd == item["fd"]
                or type(item["journalDevice"]) is not int
                or type(item["journalInode"]) is not int
            ):
                raise CapabilityError(
                    "host output capability environment is malformed"
                )
            journal_info = os.fstat(journal_fd)
            if (
                not stat.S_ISREG(journal_info.st_mode)
                or (journal_info.st_dev, journal_info.st_ino)
                != (item["journalDevice"], item["journalInode"])
                or _descriptor_access(journal_fd) != "readwrite"
            ):
                raise CapabilityError(
                    "host output journal identity or access does not match"
                )
            used_fds.add(journal_fd)
        result[capability_id] = item
        used_fds.add(item["fd"])
    return result


def _resolve_claim(value: str, *, kind: str) -> dict[str, Any] | None:
    if not isinstance(value, str) or not value.startswith(OUTPUT_CAPABILITY_PREFIX):
        if os.environ.get(HOST_ACTIVE_ENV) == "1":
            raise CapabilityError(
                f"hosted {kind} output requires a caller-provided output capability"
            )
        return None
    capability_id = value.removeprefix(OUTPUT_CAPABILITY_PREFIX)
    claim = _output_mapping().get(capability_id)
    if claim is None or claim["kind"] != kind:
        raise CapabilityError(f"host {kind} output capability is missing or invalid")
    return claim


@dataclass
class OutputFile:
    fd: int
    display_path: str

    def write_bytes(self, payload: bytes) -> None:
        info = os.fstat(self.fd)
        if not stat.S_ISREG(info.st_mode) or _descriptor_access(self.fd) not in {"write", "readwrite"}:
            raise CapabilityError("host output file capability is no longer writable")
        view = memoryview(payload)
        offset = 0
        while offset < len(view):
            written = os.pwrite(self.fd, view[offset : offset + 1024 * 1024], offset)
            if written <= 0:
                raise OSError("could not write output capability")
            offset += written
        os.ftruncate(self.fd, len(payload))
        os.fsync(self.fd)

    def write_text(self, payload: str) -> None:
        self.write_bytes(payload.encode("utf-8"))

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self) -> OutputFile:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


class OutputDirectory:
    def __init__(
        self,
        fd: int,
        display_path: str,
        *,
        tree: bool,
        components: tuple[str, ...] = (),
        journal_fd: int | None = None,
        base: tuple[str, ...] = (),
        created: set[tuple[str, ...]] | None = None,
    ) -> None:
        self.fd = fd
        self.display_path = display_path
        self.tree = tree
        self.components = components
        # Where this tree root sits below the exact output's folder (F-06).
        self.base = base
        # Folders this export created below the root, shared with every child.
        # The host may enter only these: an existing folder below the folder the
        # caller opened could be one macOS protects from the caller (F-06).
        self._created = created if created is not None else set()
        self.journal_fd = journal_fd
        self._written_names: set[str] = set()
        self._write_count = 0

    def _open_root(self) -> int:
        return os.dup(self.fd)

    def _append_journal(self, item: dict[str, Any]) -> None:
        if self.journal_fd is None:
            return
        encoded = json.dumps(
            item,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        fcntl.flock(self.journal_fd, fcntl.LOCK_EX)
        try:
            info = os.fstat(self.journal_fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or _descriptor_access(self.journal_fd) != "readwrite"
                or info.st_size + len(encoded) > _MAX_OUTPUT_JOURNAL_BYTES
            ):
                raise CapabilityError("output transaction journal is invalid or full")
            os.lseek(self.journal_fd, 0, os.SEEK_END)
            offset = 0
            while offset < len(encoded):
                written = os.write(self.journal_fd, encoded[offset:])
                if written <= 0:
                    raise OSError("could not update output transaction journal")
                offset += written
            os.fsync(self.journal_fd)
        finally:
            fcntl.flock(self.journal_fd, fcntl.LOCK_UN)

    def _open_destination_directory(self, *, create: bool) -> int:
        current = self._open_root()
        try:
            for index, component in enumerate(self.components):
                _safe_component(component, label="output directory component")
                path = self.components[: index + 1]
                try:
                    child = os.open(
                        component,
                        _directory_open_flags(),
                        dir_fd=current,
                    )
                    if path not in self._created:
                        os.close(child)
                        raise OutputExistsError(
                            f"hosted output directory {component!r} already exists; the Capability Host "
                            "creates new folders below the folder you chose but never enters existing ones"
                        )
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        child, created_identity = _create_owned_directory(
                            current,
                            component,
                        )
                    except FileExistsError as exc:
                        raise OutputExistsError(
                            f"hosted output directory {component!r} already exists"
                        ) from exc
                    self._created.add(path)
                    created_info = os.fstat(child)
                    try:
                        self._append_journal(
                            {
                                "kind": "directory",
                                "components": list(self.components[: index + 1]),
                                "device": created_info.st_dev,
                                "inode": created_info.st_ino,
                            }
                        )
                    except BaseException:
                        os.close(child)
                        raise
                os.close(current)
                current = child
            return current
        except BaseException:
            os.close(current)
            raise

    def child(self, relative: str) -> OutputDirectory:
        """Open a folder below this tree, named relative to the output's folder.

        A tree with a ``base`` was opened by the caller at that path, so only
        the part of ``relative`` below it is walked here.
        """

        if not self.tree:
            raise CapabilityError("output directory capability does not authorize child directories")
        candidate = Path(relative)
        if candidate.is_absolute():
            raise CapabilityError("output directory must be relative to its authorized root")
        components = tuple(candidate.parts)
        if self.base:
            if components[: len(self.base)] != self.base:
                raise CapabilityError("output directory is outside its authorized root")
            components = components[len(self.base) :]
        # The caller-opened root itself is a valid answer when it has a base.
        if (not components and not self.base) or len(components) > MAX_OUTPUT_COMPONENTS:
            raise CapabilityError("output directory has too many path components")
        for component in components:
            _safe_component(component, label="output directory component")
        display = os.path.join(self.display_path, *components)
        return OutputDirectory(
            os.dup(self.fd),
            display,
            tree=False,
            components=self.components + components,
            created=self._created,
            journal_fd=(
                os.dup(self.journal_fd)
                if self.journal_fd is not None
                else None
            ),
        )

    def reserve_name(self, raw_name: str, *, directory_fd: int | None = None) -> str:
        name = _safe_component(raw_name)
        candidate = name
        counter = 2
        while candidate in self._written_names or (
            directory_fd is not None
            and self._name_exists(directory_fd, candidate)
        ):
            candidate = numbered_output_name(name, counter)
            _safe_component(candidate)
            counter += 1
        self._written_names.add(candidate)
        return candidate

    @staticmethod
    def _name_exists(directory_fd: int, name: str) -> bool:
        try:
            os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True

    def _validate_existing(
        self,
        directory_fd: int,
        name: str,
    ) -> tuple[int, int] | None:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            existing = os.open(name, flags, dir_fd=directory_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise CapabilityError("refusing to replace a symlink output destination") from exc
            raise
        try:
            info = os.fstat(existing)
            if not stat.S_ISREG(info.st_mode):
                raise CapabilityError("output destination is not a regular file")
            return info.st_dev, info.st_ino
        finally:
            os.close(existing)

    def write_file(
        self,
        raw_name: str,
        *,
        content: bytes | None = None,
        source: str | Path | BinaryIO | None = None,
        reserve: bool = True,
        replace_existing: bool = True,
    ) -> str:
        if (content is None) == (source is None):
            raise ValueError("directory output requires exactly one source or content")
        if self._write_count >= MAX_OUTPUT_FILES:
            raise CapabilityError("output directory file count exceeds the supported limit")
        directory_fd = self._open_destination_directory(create=True)
        hosted = self.journal_fd is not None
        name = (
            self.reserve_name(raw_name, directory_fd=directory_fd)
            if reserve
            else _safe_component(raw_name)
        )
        temporary = f"{_TEMPORARY_PREFIX}{secrets.token_hex(16)}"
        temporary_fd = -1
        temporary_identity: tuple[int, int] | None = None
        committed_identity: tuple[int, int] | None = None
        temporary_is_linked = False
        try:
            if hosted:
                before = None
                if self._name_exists(directory_fd, name):
                    raise OutputExistsError(
                        f"hosted output asset {name!r} already exists"
                    )
            else:
                before = self._validate_existing(directory_fd, name)
            if before is not None and not replace_existing:
                raise FileExistsError(name)
            temporary_fd = os.open(
                temporary,
                (os.O_RDWR if hosted else os.O_WRONLY)
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=directory_fd,
            )
            temporary_is_linked = True
            temporary_info = os.fstat(temporary_fd)
            if hosted:
                os.fchmod(
                    temporary_fd,
                    stat.S_IMODE(temporary_info.st_mode)
                    | stat.S_IRUSR
                    | stat.S_IWUSR,
                )
                temporary_info = os.fstat(temporary_fd)
                os.unlink(temporary, dir_fd=directory_fd)
                temporary_is_linked = False
            temporary_identity = (temporary_info.st_dev, temporary_info.st_ino)
            if content is not None:
                input_stream: BinaryIO | None = None
                payload = memoryview(content)
                offset = 0
                while offset < len(payload):
                    written = os.write(temporary_fd, payload[offset : offset + 1024 * 1024])
                    if written <= 0:
                        raise OSError("could not write output asset")
                    offset += written
            else:
                close_input = False
                if isinstance(source, (str, Path)):
                    input_stream = open(source, "rb")
                    close_input = True
                else:
                    input_stream = source
                assert input_stream is not None
                try:
                    while True:
                        chunk = input_stream.read(1024 * 1024)
                        if not chunk:
                            break
                        view = memoryview(chunk)
                        offset = 0
                        while offset < len(view):
                            written = os.write(temporary_fd, view[offset:])
                            if written <= 0:
                                raise OSError("could not write output asset")
                            offset += written
                finally:
                    if close_input:
                        input_stream.close()
            os.fsync(temporary_fd)
            temporary_info = os.fstat(temporary_fd)
            if (temporary_info.st_dev, temporary_info.st_ino) != temporary_identity:
                raise CapabilityError("output asset staging descriptor changed")
            if not hosted:
                os.close(temporary_fd)
                temporary_fd = -1
            if before is None:
                while True:
                    try:
                        if hosted:
                            committed_identity = _clone_file_no_replace(
                                temporary_fd,
                                directory_fd,
                                name,
                            )
                        else:
                            os.link(
                                temporary,
                                name,
                                src_dir_fd=directory_fd,
                                dst_dir_fd=directory_fd,
                                follow_symlinks=False,
                            )
                            committed_identity = temporary_identity
                        break
                    except FileExistsError:
                        if not (hosted and reserve):
                            if hosted:
                                raise OutputExistsError(
                                    f"hosted output asset {name!r} already exists"
                                )
                            raise
                        name = self.reserve_name(
                            raw_name,
                            directory_fd=directory_fd,
                        )
                assert committed_identity is not None
                self._append_journal(
                    {
                        "kind": "file",
                        "components": list(self.components),
                        "name": name,
                        "device": committed_identity[0],
                        "inode": committed_identity[1],
                    }
                )
            else:
                if hosted:
                    raise OutputExistsError(
                        f"hosted output asset {name!r} already exists"
                    )
                if self._validate_existing(directory_fd, name) != before:
                    raise CapabilityError(
                        "output asset destination changed before commit"
                    )
                os.replace(
                    temporary,
                    name,
                    src_dir_fd=directory_fd,
                    dst_dir_fd=directory_fd,
                )
                committed_identity = temporary_identity
            assert committed_identity is not None
            self._write_count += 1
            return os.path.join(self.display_path, name)
        finally:
            if temporary_fd >= 0:
                os.close(temporary_fd)
            if temporary_is_linked:
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except OSError:
                    pass
            os.close(directory_fd)

    def close(self) -> None:
        try:
            os.close(self.fd)
        finally:
            if self.journal_fd is not None:
                os.close(self.journal_fd)
                self.journal_fd = None

    def __enter__(self) -> OutputDirectory:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def resolve_output_file(value: str) -> OutputFile | None:
    claim = _resolve_claim(value, kind="file")
    if claim is None:
        return None
    return OutputFile(os.dup(claim["fd"]), claim["displayPath"])


def write_output_text(value: str, payload: str) -> tuple[str, bool]:
    """Write text to a direct path or a hosted exact-file capability."""

    output = resolve_output_file(value)
    if output is not None:
        try:
            output.write_text(payload)
            return output.display_path, True
        finally:
            output.close()
    with open(value, "w", encoding="utf-8") as handle:
        handle.write(payload)
    return value, False


def resolve_output_directory(value: str) -> OutputDirectory | None:
    claim = _resolve_claim(value, kind="directory")
    if claim is None:
        return None
    return OutputDirectory(
        os.dup(claim["fd"]),
        claim["displayPath"],
        tree=claim["tree"],
        journal_fd=os.dup(claim["journalFd"]),
        base=_base_components(claim["base"]) if "base" in claim else (),
    )


def _document_url_path(display_path: str) -> str:
    """Quote a path the way exported Markdown links quote asset paths."""

    return quote(display_path.replace(os.sep, "/"), safe="/._~-:")


def _receipt_substitutions(
    receipts: list[dict[str, Any]],
    *,
    url_paths: bool = False,
) -> dict[str, str]:
    """Map host placeholders to caller paths.

    ``url_paths`` is for an exported document, where an absolute placeholder
    only ever appears inside an already-quoted asset link, so its caller path
    must be quoted too. Receipts on stdout and stderr keep raw paths.
    """

    substitutions: dict[str, str] = {}
    normalized: list[tuple[dict[str, Any], str, str]] = []

    def add(placeholder: str, display_path: str) -> None:
        if (
            placeholder in substitutions
            and substitutions[placeholder] != display_path
        ):
            raise CapabilityError("output receipt contains a conflicting placeholder")
        substitutions[placeholder] = display_path

    for item in receipts:
        capability_id = item.get("id")
        display_path = item.get("displayPath")
        if not isinstance(capability_id, str) or not isinstance(display_path, str):
            raise CapabilityError("output receipt is malformed")
        placeholder = item.get("placeholder", f"{_DISPLAY_ROOT}/{capability_id}")
        if not isinstance(placeholder, str) or not placeholder:
            raise CapabilityError("output receipt is malformed")
        add(
            placeholder,
            _document_url_path(display_path) if url_paths else display_path,
        )
        normalized.append((item, placeholder, display_path))

    # Explicit hosted asset directories and exact output files have separate
    # virtual roots. The renderer writes their virtual relative relationship
    # into Markdown, so translate that relationship entirely in the caller.
    output_files = [
        value
        for value in normalized
        if value[0].get("kind") == "file" and value[0].get("substitute") is True
    ]
    directories = [value for value in normalized if value[0].get("kind") == "directory"]
    for _file, file_placeholder, file_display_path in output_files:
        placeholder_parent = os.path.dirname(file_placeholder)
        display_parent = os.path.dirname(file_display_path)
        for _directory, directory_placeholder, directory_display_path in directories:
            placeholder_relative = os.path.relpath(
                directory_placeholder,
                placeholder_parent,
            ).replace(os.sep, "/")
            display_relative = os.path.relpath(
                directory_display_path,
                display_parent,
            ).replace(os.sep, "/")
            # A directory capability linked as the exact output parent already
            # produces final relative asset URLs. Registering ``./`` here would
            # rewrite ordinary note prose such as ``./install.sh``.
            if placeholder_relative == ".":
                continue
            placeholder_prefix = f"{placeholder_relative.rstrip('/')}/"
            display_prefix = (
                ""
                if display_relative == "."
                else f"{_document_url_path(display_relative).rstrip('/')}/"
            )
            add(placeholder_prefix, display_prefix)
    return substitutions


def _substitution_pattern(
    substitutions: dict[str, str],
    *,
    binary: bool,
) -> re.Pattern[str] | re.Pattern[bytes] | None:
    if not substitutions:
        return None
    placeholders = sorted(substitutions, key=len, reverse=True)
    if binary:
        return re.compile(
            b"|".join(re.escape(placeholder.encode()) for placeholder in placeholders)
        )
    return re.compile("|".join(re.escape(placeholder) for placeholder in placeholders))


def _substitute_bytes(
    payload: bytes,
    receipts: list[dict[str, Any]],
    *,
    max_bytes: int | None = None,
    url_paths: bool = False,
) -> bytes:
    substitutions = _receipt_substitutions(receipts, url_paths=url_paths)
    pattern = _substitution_pattern(substitutions, binary=True)
    if pattern is None:
        if max_bytes is not None and len(payload) > max_bytes:
            raise OutputTransformationTooLarge(
                "Capability Host output exceeds the transformation limit"
            )
        return payload
    replacements = {
        placeholder.encode(): os.fsencode(display_path)
        for placeholder, display_path in substitutions.items()
    }
    projected = len(payload)
    for match in pattern.finditer(payload):
        projected += len(replacements[match.group(0)]) - len(match.group(0))
        if max_bytes is not None and projected > max_bytes:
            raise OutputTransformationTooLarge(
                "Capability Host output exceeds the transformation limit"
            )
    return pattern.sub(lambda match: replacements[match.group(0)], payload)


def _project_substituted_bytes_size(
    payload: bytes,
    receipts: list[dict[str, Any]],
) -> int:
    substitutions = _receipt_substitutions(receipts)
    pattern = _substitution_pattern(substitutions, binary=True)
    if pattern is None:
        return len(payload)
    replacements = {
        placeholder.encode(): os.fsencode(display_path)
        for placeholder, display_path in substitutions.items()
    }
    projected = len(payload)
    for match in pattern.finditer(payload):
        projected += len(replacements[match.group(0)]) - len(match.group(0))
    return projected


def _json_string_content_size(value: str) -> int:
    size = 0
    for character in value:
        codepoint = ord(character)
        if character in {'"', "\\"} or codepoint in {8, 9, 10, 12, 13}:
            size += 2
        elif codepoint < 32:
            size += 6
        elif codepoint < 128:
            size += 1
        elif codepoint < 2048:
            size += 2
        elif 0xD800 <= codepoint <= 0xDFFF:
            raise CapabilityError("Capability Host JSON output could not be transformed")
        elif codepoint < 65536:
            size += 3
        else:
            size += 4
    return size


def _project_json_string_size(
    value: str,
    pattern: re.Pattern[str] | None,
    substitutions: dict[str, str],
) -> int:
    if pattern is None:
        return _json_string_content_size(value) + 2
    size = 2
    offset = 0
    for match in pattern.finditer(value):
        size += _json_string_content_size(value[offset : match.start()])
        size += _json_string_content_size(substitutions[match.group(0)])
        offset = match.end()
    return size + _json_string_content_size(value[offset:])


def _project_json_size(
    value: Any,
    pattern: re.Pattern[str] | None,
    substitutions: dict[str, str],
    *,
    level: int = 0,
    max_bytes: int | None = None,
) -> int:
    def checked(total: int) -> int:
        if max_bytes is not None and total > max_bytes:
            raise OutputTransformationTooLarge(
                "Capability Host output exceeds the transformation limit"
            )
        return total

    if isinstance(value, str):
        return checked(_project_json_string_size(value, pattern, substitutions))
    if value is None:
        return checked(4)
    if value is True:
        return checked(4)
    if value is False:
        return checked(5)
    if type(value) is int:
        return checked(len(str(value)))
    if isinstance(value, float):
        try:
            encoded_float = json.dumps(value, allow_nan=False)
        except ValueError as exc:
            raise CapabilityError("Capability Host output is not valid JSON") from exc
        return checked(len(encoded_float))
    if isinstance(value, list):
        if not value:
            return checked(2)
        total = 2  # opening bracket and newline
        for index, child in enumerate(value):
            total += 2 * (level + 1)
            total += _project_json_size(
                child,
                pattern,
                substitutions,
                level=level + 1,
                max_bytes=None if max_bytes is None else max_bytes - total,
            )
            if index + 1 < len(value):
                total += 2  # comma and newline
            checked(total)
        return checked(total + 1 + (2 * level) + 1)
    if isinstance(value, dict):
        if not value:
            return checked(2)
        total = 2  # opening brace and newline
        for index, (key, child) in enumerate(value.items()):
            if not isinstance(key, str):
                raise CapabilityError("Capability Host output is not valid JSON")
            total += 2 * (level + 1)
            total += _project_json_string_size(key, None, substitutions) + 2
            total += _project_json_size(
                child,
                pattern,
                substitutions,
                level=level + 1,
                max_bytes=None if max_bytes is None else max_bytes - total,
            )
            if index + 1 < len(value):
                total += 2  # comma and newline
            checked(total)
        return checked(total + 1 + (2 * level) + 1)
    raise CapabilityError("Capability Host output is not valid JSON")


def _substitute_json_bytes(
    payload: bytes,
    receipts: list[dict[str, Any]],
    *,
    max_bytes: int | None = None,
) -> bytes:
    if not payload:
        return payload
    substitutions = _receipt_substitutions(receipts)
    try:
        value = json.loads(
            payload,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise CapabilityError("Capability Host output is not valid JSON") from exc

    pattern = _substitution_pattern(substitutions, binary=False)
    projected = _project_json_size(
        value,
        pattern,
        substitutions,
        max_bytes=max_bytes,
    )
    if payload.endswith(b"\n"):
        projected += 1
        if max_bytes is not None and projected > max_bytes:
            raise OutputTransformationTooLarge(
                "Capability Host output exceeds the transformation limit"
            )

    def rewrite(item: Any) -> Any:
        if isinstance(item, str):
            if pattern is None:
                return item
            return pattern.sub(lambda match: substitutions[match.group(0)], item)
        if isinstance(item, list):
            return [rewrite(child) for child in item]
        if isinstance(item, dict):
            # NotesCTL JSON object keys are schema, never output destinations.
            return {key: rewrite(child) for key, child in item.items()}
        return item

    try:
        rewritten = rewrite(value)
        encoder = json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False)
        chunks: list[bytes] = []
        encoded_size = 0
        for chunk in encoder.iterencode(rewritten):
            encoded_chunk = chunk.encode("utf-8")
            encoded_size += len(encoded_chunk)
            if encoded_size > projected:
                raise CapabilityError(
                    "Capability Host JSON output exceeded its projected size"
                )
            chunks.append(encoded_chunk)
        encoded = b"".join(chunks)
    except (RecursionError, TypeError, ValueError, UnicodeEncodeError) as exc:
        raise CapabilityError("Capability Host JSON output could not be transformed") from exc
    if payload.endswith(b"\n"):
        encoded += b"\n"
    return encoded


def _reject_json_constant(constant: str) -> Never:
    raise ValueError(f"invalid JSON constant: {constant}")


def _project_substituted_json_size(
    payload: bytes,
    receipts: list[dict[str, Any]],
) -> int:
    if not payload:
        return 0
    substitutions = _receipt_substitutions(receipts)
    try:
        value = json.loads(payload, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise CapabilityError("Capability Host output is not valid JSON") from exc
    projected = _project_json_size(
        value,
        _substitution_pattern(substitutions, binary=False),
        substitutions,
    )
    return projected + int(payload.endswith(b"\n"))


def project_output_receipt_size(
    payload: bytes,
    receipts: list[dict[str, Any]],
    *,
    json_mode: bool = False,
) -> int:
    """Return the exact transformed size without expanding receipt paths."""

    if json_mode:
        return _project_substituted_json_size(payload, receipts)
    return _project_substituted_bytes_size(payload, receipts)


def substitute_output_receipts(
    payload: bytes,
    receipts: list[dict[str, Any]],
    *,
    json_mode: bool = False,
    max_bytes: int | None = None,
) -> bytes:
    """Replace unguessable host placeholders with client-only display paths."""

    if json_mode:
        return _substitute_json_bytes(payload, receipts, max_bytes=max_bytes)
    return _substitute_bytes(payload, receipts, max_bytes=max_bytes)


def _receipt_file_descriptor(item: dict[str, Any]) -> int:
    descriptor = item.get("stagingFd")
    expected = (item.get("stagingDevice"), item.get("stagingInode"))
    if type(descriptor) is not int or descriptor < 0:
        raise CapabilityError("output staging descriptor is missing")
    try:
        info = os.fstat(descriptor)
    except OSError as exc:
        raise CapabilityError("output staging descriptor changed before commit") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or _descriptor_access(descriptor) != "readwrite"
        or (info.st_dev, info.st_ino) != expected
    ):
        raise CapabilityError("output staging descriptor changed before commit")
    return descriptor


def _rewrite_staged_text(
    item: dict[str, Any],
    receipts: list[dict[str, Any]],
) -> None:
    descriptor = _receipt_file_descriptor(item)
    info = os.fstat(descriptor)
    chunks: list[bytes] = []
    offset = 0
    while offset < info.st_size:
        chunk = os.pread(descriptor, min(info.st_size - offset, 1024 * 1024), offset)
        if not chunk:
            raise CapabilityError("output staging descriptor is truncated")
        chunks.append(chunk)
        offset += len(chunk)
    original = b"".join(chunks)
    rewritten = _substitute_bytes(original, receipts, url_paths=True)
    if rewritten == original:
        return
    view = memoryview(rewritten)
    offset = 0
    while offset < len(view):
        written = os.pwrite(descriptor, view[offset : offset + 1024 * 1024], offset)
        if written <= 0:
            raise OSError("could not rewrite output staging descriptor")
        offset += written
    os.ftruncate(descriptor, len(rewritten))
    os.fsync(descriptor)


def _open_receipt_directory(
    item: dict[str, Any],
) -> int:
    retained = item.get("directoryFd")
    if type(retained) is not int or retained < 0:
        raise CapabilityError(
            "output directory descriptor changed before command completion"
        )
    try:
        info = os.fstat(retained)
    except OSError as exc:
        raise CapabilityError(
            "output directory descriptor changed before command completion"
        ) from exc
    expected = (item["device"], item["inode"])
    if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected:
        raise CapabilityError(
            "output directory descriptor changed before command completion"
        )
    if _path_identity(item["directoryPath"]) != expected:
        raise CapabilityError("output directory changed before command completion")
    return os.dup(retained)


def _journal_records(
    item: dict[str, Any],
) -> list[dict[str, Any]]:
    expected = (item["journalDevice"], item["journalInode"])
    journal_fd = item.get("journalFd")
    if type(journal_fd) is not int or journal_fd < 0:
        raise CapabilityError(
            "output transaction journal changed before command completion"
        )
    try:
        info = os.fstat(journal_fd)
    except OSError as exc:
        raise CapabilityError(
            "output transaction journal changed before command completion"
        ) from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or (info.st_dev, info.st_ino) != expected
        or info.st_size > _MAX_OUTPUT_JOURNAL_BYTES
    ):
        raise CapabilityError(
            "output transaction journal changed before command completion"
        )
    chunks: list[bytes] = []
    offset = 0
    while offset < info.st_size:
        chunk = os.pread(journal_fd, min(info.st_size - offset, 1024 * 1024), offset)
        if not chunk:
            raise CapabilityError("output transaction journal is truncated")
        chunks.append(chunk)
        offset += len(chunk)
    payload = b"".join(chunks)

    records: list[dict[str, Any]] = []
    pieces = payload.split(b"\n")
    complete_lines = pieces[:-1]
    trailing = pieces[-1]
    maximum = MAX_OUTPUT_FILES * (MAX_OUTPUT_COMPONENTS + 1)
    if len(complete_lines) > maximum:
        raise CapabilityError("output transaction journal has too many records")
    for raw_line in complete_lines:
        try:
            record = _validated_journal_record(raw_line)
        except CapabilityError:
            raise
        records.append(record)
    if trailing:
        raise CapabilityError("output transaction journal is malformed")
    return records


def _validated_journal_record(raw_line: bytes) -> dict[str, Any]:
    try:
        line = raw_line.decode("utf-8")
        record = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise CapabilityError("output transaction journal is malformed") from exc
    if not isinstance(record, dict) or record.get("kind") not in {
        "file",
        "directory",
    }:
        raise CapabilityError("output transaction journal is malformed")
    expected_keys = {"kind", "components", "device", "inode"}
    if record["kind"] == "file":
        expected_keys.add("name")
    if (
        set(record) != expected_keys
        or not isinstance(record["components"], list)
        or len(record["components"]) > MAX_OUTPUT_COMPONENTS
        or type(record["device"]) is not int
        or type(record["inode"]) is not int
    ):
        raise CapabilityError("output transaction journal is malformed")
    for component in record["components"]:
        _safe_component(component, label="output directory component")
    if record["kind"] == "file":
        _safe_component(record["name"])
    elif not record["components"]:
        raise CapabilityError("output transaction journal is malformed")
    return record


def _open_journal_components(
    directory_fd: int,
    components: list[str],
) -> int | None:
    current = os.dup(directory_fd)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        for component in components:
            try:
                child = os.open(component, flags, dir_fd=current)
            except OSError:
                os.close(current)
                return None
            os.close(current)
            current = child
        return current
    except BaseException:
        os.close(current)
        raise


def _journal_record_matches(directory_fd: int, record: dict[str, Any]) -> bool:
    expected = (record["device"], record["inode"])
    if record["kind"] == "directory":
        descriptor = _open_journal_components(directory_fd, record["components"])
        if descriptor is None:
            return False
        try:
            info = os.fstat(descriptor)
            return (info.st_dev, info.st_ino) == expected
        finally:
            os.close(descriptor)
    parent = _open_journal_components(directory_fd, record["components"])
    if parent is None:
        return False
    try:
        try:
            info = os.stat(record["name"], dir_fd=parent, follow_symlinks=False)
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == expected
    finally:
        os.close(parent)


def _remove_unconsumed_claim_files(receipts: list[dict[str, Any]]) -> None:
    """Remove directory proof and journal names the host never consumed.

    The host unlinks both names when it validates a request. A request that
    failed before that point (an unreachable or busy host) must not leave them
    in the caller's directory. Only the exact inodes this client created go.
    """

    for item in receipts:
        directory_fd = item.get("directoryFd")
        if item.get("kind") != "directory" or type(directory_fd) is not int or directory_fd < 0:
            continue
        for name, identity in (
            (item.get("proofName"), (item.get("proofDevice"), item.get("proofInode"))),
            (item.get("journalName"), (item.get("journalDevice"), item.get("journalInode"))),
        ):
            if not isinstance(name, str):
                continue
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity:
                    os.unlink(name, dir_fd=directory_fd)
            except OSError:
                pass


def _close_receipt_descriptors(receipts: list[dict[str, Any]]) -> None:
    for item in receipts:
        keys = (
            ("stagingFd", "parentFd")
            if item.get("kind") == "file"
            else ("journalFd", "directoryFd")
            if item.get("kind") == "directory"
            else ()
        )
        for key in keys:
            descriptor = item.get(key)
            if type(descriptor) is int and descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
                item[key] = -1


def _receipt_parent_descriptor(item: dict[str, Any]) -> int:
    descriptor = item.get("parentFd")
    if type(descriptor) is not int or descriptor < 0:
        raise CapabilityError("output parent descriptor is missing")
    try:
        info = os.fstat(descriptor)
    except OSError as exc:
        raise CapabilityError("output parent descriptor changed before commit") from exc
    expected = (item.get("parentDevice"), item.get("parentInode"))
    if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected:
        raise CapabilityError("output parent descriptor changed before commit")
    if _path_identity(item["parentPath"]) != expected:
        raise CapabilityError("output parent directory changed before commit")
    return descriptor


def _publish_receipt_file(item: dict[str, Any]) -> None:
    staging_fd = _receipt_file_descriptor(item)
    parent_fd = _receipt_parent_descriptor(item)
    output_name = item["outputName"]
    try:
        published_identity = _clone_file_no_replace(
            staging_fd,
            parent_fd,
            output_name,
        )
    except FileExistsError as exc:
        raise OutputExistsError(
            f"hosted output {item['displayPath']!r} already exists; "
            "choose a new path or remove it first"
        ) from exc
    item["publishedDevice"], item["publishedInode"] = published_identity
    try:
        published = os.stat(
            output_name,
            dir_fd=parent_fd,
            follow_symlinks=False,
        )
    except OSError as exc:
        raise CapabilityError("output destination changed during commit") from exc
    current_identity = (published.st_dev, published.st_ino)
    if not stat.S_ISREG(published.st_mode) or current_identity != published_identity:
        raise CapabilityError("output destination changed during commit")


def finalize_output_receipts(
    receipts: list[dict[str, Any]],
    *,
    success: bool,
) -> None:
    """Publish one exact file after success without deleting shared names."""

    prepared: list[tuple[dict[str, Any], int, list[dict[str, Any]]]] = []
    try:
        if not success:
            return

        files = [item for item in receipts if item.get("kind") == "file"]
        if len(files) > 1:
            raise CapabilityError(
                "hosted output supports only one exact output file per request"
            )

        for item in receipts:
            if item.get("kind") != "directory":
                continue
            directory_fd = _open_receipt_directory(item)
            try:
                records = _journal_records(item)
            except BaseException:
                os.close(directory_fd)
                raise
            prepared.append((item, directory_fd, records))

        for _item, directory_fd, records in prepared:
            if not all(
                _journal_record_matches(directory_fd, record)
                for record in records
            ):
                raise CapabilityError(
                    "output transaction artifacts changed before command completion"
                )

        for item in files:
            _receipt_file_descriptor(item)
            parent_fd = _receipt_parent_descriptor(item)
            try:
                os.stat(
                    item["outputName"],
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                pass
            else:
                raise OutputExistsError(
                    f"hosted output {item['displayPath']!r} already exists; "
                    "choose a new path or remove it first"
                )

        for item in files:
            if item.get("substitute"):
                _rewrite_staged_text(item, receipts)

        for item in files:
            _publish_receipt_file(item)
    finally:
        for _item, directory_fd, _records in prepared:
            os.close(directory_fd)
        _remove_unconsumed_claim_files(receipts)
        _close_receipt_descriptors(receipts)
