"""Bounded UTF-8 input readers shared by CLI document commands."""

from __future__ import annotations

import errno
import json
import os
import stat
from typing import IO, Any


_READ_CHUNK_SIZE = 65_536
MAX_USER_JSON_DEPTH = 64


class _NonFiniteJSONNumber(ValueError):
    """Internal marker for JSON constants that RFC 8259 does not permit."""


def _reject_non_finite_json_number(value: str) -> None:
    raise _NonFiniteJSONNumber(f"non-finite number {value!r}")


def validate_json_nesting(
    value: Any,
    *,
    label: str,
    max_depth: int = MAX_USER_JSON_DEPTH,
) -> None:
    """Reject JSON containers nested deeply enough to exhaust Python's stack.

    The walk is iterative on purpose: validation itself must remain safe for a
    hostile document. JSON cannot contain cycles, but ``seen`` also keeps this
    helper safe when a Python caller supplies a shared or cyclic container.
    """
    # A top-level object or array is the first container level. Starting at
    # one makes the documented 64-level limit exact: 64 containers pass and a
    # 65th is rejected.
    stack: list[tuple[Any, int]] = [(value, 1)]
    seen: set[int] = set()
    while stack:
        item, depth = stack.pop()
        if not isinstance(item, (dict, list)):
            continue
        if depth > max_depth:
            raise ValueError(
                f"{label} exceeds the {max_depth}-level JSON nesting limit"
            )
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        children = item.values() if isinstance(item, dict) else item
        stack.extend((child, depth + 1) for child in children)


def load_user_json(text: str, *, label: str) -> Any:
    """Decode user JSON and enforce the shared nesting bound."""
    try:
        value = json.loads(
            text,
            parse_constant=_reject_non_finite_json_number,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    except _NonFiniteJSONNumber as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    except RecursionError as exc:
        raise ValueError(
            f"{label} exceeds the {MAX_USER_JSON_DEPTH}-level JSON nesting limit"
        ) from exc
    validate_json_nesting(value, label=label)
    return value


def read_bounded_utf8_file(path: str, *, label: str, max_bytes: int) -> str:
    """Read one regular, non-symlink UTF-8 file up to ``max_bytes`` bytes."""
    if not path:
        raise ValueError(f"{label} path must be non-empty")
    from .capability_consumer import resolve_file_uri

    capability_fd = resolve_file_uri(path, access="read")
    if capability_fd is not None:
        try:
            data = _read_bounded_bytes(capability_fd, label=label, max_bytes=max_bytes)
        finally:
            os.close(capability_fd)
        return _decode_utf8(data, label=label)
    if os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") == "1":
        raise ValueError(f"{label} requires a caller-provided file capability")
    expanded = os.path.abspath(os.path.expanduser(path))
    try:
        path_stat = os.lstat(expanded)
    except OSError as exc:
        raise ValueError(f"could not read {label}: {exc}") from exc
    if stat.S_ISLNK(path_stat.st_mode) or not stat.S_ISREG(path_stat.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink file")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(expanded, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{label} must be a regular non-symlink file") from exc
        raise ValueError(f"could not read {label}: {exc}") from exc
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError(f"{label} must be a regular non-symlink file")
        data = _read_bounded_bytes(descriptor, label=label, max_bytes=max_bytes)
    finally:
        os.close(descriptor)
    return _decode_utf8(data, label=label)


def read_bounded_utf8_stream(
    stream: IO[str] | IO[bytes],
    *,
    label: str,
    max_bytes: int,
) -> str:
    """Read a text or binary stream while enforcing its UTF-8 byte size."""
    text_chunks: list[str] = []
    byte_chunks: list[bytes] = []
    stream_kind: type[str] | type[bytes] | None = None
    encoded_size = 0
    while True:
        try:
            chunk = stream.read(_READ_CHUNK_SIZE)
        except OSError as exc:
            raise ValueError(f"could not read {label}: {exc}") from exc
        if not chunk:
            break
        if isinstance(chunk, str):
            if stream_kind is bytes:
                raise ValueError(f"{label} returned mixed text and binary data")
            stream_kind = str
            try:
                chunk_size = len(chunk.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise ValueError(f"{label} must be UTF-8") from exc
            encoded_size += chunk_size
            if encoded_size > max_bytes:
                raise _size_error(label, max_bytes)
            text_chunks.append(chunk)
            continue
        if isinstance(chunk, bytes):
            if stream_kind is str:
                raise ValueError(f"{label} returned mixed text and binary data")
            stream_kind = bytes
            encoded_size += len(chunk)
            if encoded_size > max_bytes:
                raise _size_error(label, max_bytes)
            byte_chunks.append(chunk)
            continue
        raise ValueError(f"{label} did not return text or bytes")

    if stream_kind is bytes:
        return _decode_utf8(b"".join(byte_chunks), label=label)
    text = "".join(text_chunks)
    return text[1:] if text.startswith("\ufeff") else text


def _read_bounded_bytes(descriptor: int, *, label: str, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while size <= max_bytes:
        try:
            chunk = os.read(
                descriptor,
                min(_READ_CHUNK_SIZE, max_bytes + 1 - size),
            )
        except OSError as exc:
            raise ValueError(f"could not read {label}: {exc}") from exc
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > max_bytes:
        raise _size_error(label, max_bytes)
    return b"".join(chunks)


def _decode_utf8(data: bytes, *, label: str) -> str:
    try:
        # utf-8-sig drops one leading byte-order mark, which some editors
        # write; kept, it would hide a Markdown H1 or break JSON parsing.
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} must be UTF-8") from exc


def _size_error(label: str, max_bytes: int) -> ValueError:
    return ValueError(f"{label} exceeds the {max_bytes}-byte input limit")
