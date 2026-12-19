"""Resolve validated opaque capabilities inside the protected host child."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from typing import Any

from .host_capabilities import CAPABILITY_ENV, CAPABILITY_URI_PREFIX, CapabilityError


def _mapping() -> dict[str, int]:
    raw = os.environ.get(CAPABILITY_ENV, "")
    try:
        value = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, RecursionError) as exc:
        raise CapabilityError("host capability environment is malformed") from exc
    if not isinstance(value, dict):
        raise CapabilityError("host capability environment is malformed")
    result: dict[str, int] = {}
    seen_fds: set[int] = set()
    for opaque, descriptor in value.items():
        if (
            not isinstance(opaque, str)
            or len(opaque) != 32
            or any(character not in "0123456789abcdef" for character in opaque)
            or type(descriptor) is not int
            or descriptor < 0
            or descriptor in seen_fds
        ):
            raise CapabilityError("host capability environment is malformed")
        try:
            os.fstat(descriptor)
        except OSError as exc:
            raise CapabilityError("host capability descriptor is unavailable") from exc
        result[opaque] = descriptor
        seen_fds.add(descriptor)
    return result


def resolve_file_uri(value: str, *, access: str = "read") -> int | None:
    """Return an owned duplicate for a capability URI, or None for a normal path."""

    if not value.startswith(CAPABILITY_URI_PREFIX):
        return None
    opaque = value.removeprefix(CAPABILITY_URI_PREFIX)
    descriptor = _mapping().get(opaque)
    if descriptor is None:
        raise CapabilityError("host file capability is missing or invalid")
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode):
        raise CapabilityError("host file capability is not a regular file")
    mode = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
    readable = mode in {os.O_RDONLY, os.O_RDWR}
    writable = mode in {os.O_WRONLY, os.O_RDWR}
    if (access == "read" and not readable) or (access == "write" and not writable):
        raise CapabilityError(f"host file capability is not {access}able")
    return os.dup(descriptor)


def rewrite_for_subprocess(value: Any) -> tuple[Any, tuple[int, ...]]:
    """Rewrite capability URIs recursively and return FDs that must survive exec."""

    passed: dict[int, None] = {}

    def rewrite(item: Any, *, path_field: bool = False) -> Any:
        if path_field and isinstance(item, str) and item.startswith(CAPABILITY_URI_PREFIX):
            descriptor = resolve_file_uri(item, access="read")
            assert descriptor is not None
            passed[descriptor] = None
            return f"/dev/fd/{descriptor}"
        if isinstance(item, list):
            return [rewrite(child) for child in item]
        if isinstance(item, dict):
            return {
                key: rewrite(child, path_field=key in {"file", "filePath"})
                for key, child in item.items()
            }
        return item

    try:
        return rewrite(value), tuple(passed)
    except BaseException:
        for descriptor in passed:
            os.close(descriptor)
        raise
