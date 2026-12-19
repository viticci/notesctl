"""Descriptor-backed capabilities transported through the local host socket."""

from __future__ import annotations

import fcntl
import os
import stat
import uuid
from dataclasses import dataclass, field
from typing import Any


MAX_CAPABILITY_FDS = 128
CAPABILITY_ENV = "NOTESCTL_HOST_CAPABILITIES"
# Prefix of the opaque strings that stand in for caller files in a hosted request.
CAPABILITY_URI_PREFIX = "notesctl-capability:"
_ACCESS = frozenset({"read", "write", "readwrite"})
_KINDS = frozenset({"file", "directory"})


class CapabilityError(ValueError):
    pass


def _descriptor_access(fd: int) -> str:
    mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
    if mode == os.O_RDONLY:
        return "read"
    if mode == os.O_WRONLY:
        return "write"
    if mode == os.O_RDWR:
        return "readwrite"
    raise CapabilityError("capability descriptor has an unsupported access mode")


@dataclass
class CapabilityBundle:
    """Own a bounded set of descriptors keyed by unguessable request-local IDs."""

    descriptors: dict[str, int] = field(default_factory=dict)
    metadata: list[dict[str, Any]] = field(default_factory=list)
    output_metadata: list[dict[str, Any]] = field(default_factory=list)
    output_receipts: list[dict[str, Any]] = field(default_factory=list)
    _closed: bool = False

    def add(self, fd: int, *, kind: str, access: str) -> str:
        if self._closed:
            raise CapabilityError("capability bundle is closed")
        if len(self.descriptors) >= MAX_CAPABILITY_FDS:
            raise CapabilityError("too many capability descriptors")
        if kind not in _KINDS or access not in _ACCESS:
            raise CapabilityError("capability kind or access is invalid")
        owned = os.dup(fd)
        try:
            info = os.fstat(owned)
            actual_kind = "directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else None
            if actual_kind != kind:
                raise CapabilityError("capability descriptor has the wrong type")
            actual_access = _descriptor_access(owned)
            if access == "read" and actual_access not in {"read", "readwrite"}:
                raise CapabilityError("capability descriptor is not readable")
            if access == "write" and actual_access not in {"write", "readwrite"}:
                raise CapabilityError("capability descriptor is not writable")
            if access == "readwrite" and actual_access != "readwrite":
                raise CapabilityError("capability descriptor is not readable and writable")
            capability_id = uuid.uuid4().hex
            self.descriptors[capability_id] = owned
            self.metadata.append(
                {
                    "id": capability_id,
                    "kind": kind,
                    "access": access,
                    "device": info.st_dev,
                    "inode": info.st_ino,
                }
            )
            return capability_id
        except BaseException:
            os.close(owned)
            raise

    @property
    def fds(self) -> tuple[int, ...]:
        return tuple(self.descriptors.values())

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for fd in self.descriptors.values():
            try:
                os.close(fd)
            except OSError:
                pass
        self.descriptors.clear()

    def __enter__(self) -> CapabilityBundle:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def validate_received(metadata: Any, fds: list[int]) -> CapabilityBundle:
    """Bind received rights to validated opaque metadata in transport order."""

    bundle = CapabilityBundle()
    try:
        if not isinstance(metadata, list) or len(metadata) > MAX_CAPABILITY_FDS:
            raise CapabilityError("capability metadata is malformed")
        if len(metadata) != len(fds):
            raise CapabilityError("capability descriptor count does not match metadata")
        seen: set[str] = set()
        for item, fd in zip(metadata, fds, strict=True):
            if not isinstance(item, dict) or set(item) != {"id", "kind", "access", "device", "inode"}:
                raise CapabilityError("capability metadata is malformed")
            capability_id = item["id"]
            kind = item["kind"]
            access = item["access"]
            if (
                not isinstance(capability_id, str)
                or len(capability_id) != 32
                or any(character not in "0123456789abcdef" for character in capability_id)
                or capability_id in seen
            ):
                raise CapabilityError("capability ID is invalid or duplicated")
            if not isinstance(kind, str) or not isinstance(access, str) or kind not in _KINDS or access not in _ACCESS:
                raise CapabilityError("capability kind or access is invalid")
            if type(item["device"]) is not int or type(item["inode"]) is not int:
                raise CapabilityError("capability identity is malformed")
            info = os.fstat(fd)
            actual_kind = "directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else None
            if actual_kind != kind or (info.st_dev, info.st_ino) != (item["device"], item["inode"]):
                raise CapabilityError("capability descriptor identity or type does not match")
            actual_access = _descriptor_access(fd)
            if (
                (access == "read" and actual_access not in {"read", "readwrite"})
                or (access == "write" and actual_access not in {"write", "readwrite"})
                or (access == "readwrite" and actual_access != "readwrite")
            ):
                raise CapabilityError("capability descriptor access does not match")
            seen.add(capability_id)
            os.set_inheritable(fd, False)
            bundle.descriptors[capability_id] = fd
            bundle.metadata.append(item)
        return bundle
    except BaseException:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
