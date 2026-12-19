"""Unprivileged URL/resolver runtime for stable paragraph links."""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
import sys
from pathlib import Path
from typing import Any

from .paragraph_links import (
    AnchorStore,
    ParagraphLinkError,
    heal_anchor,
    open_healed,
)
from .protocol_contract import (
    HOST_PROTOCOL_VERSION,
    PRIVATE_PROTOCOL_VERSION,
    REQUIRED_PRIVATE_ACTIONS,
)


PROTOCOL_VERSION = HOST_PROTOCOL_VERSION
MAX_RESPONSE_BYTES = 192 * 1024 * 1024
MAX_REQUEST_BYTES = 12 * 1024 * 1024
SOCKET_ENV = "NOTESCTL_READ_BROKER_SOCKET"


def _socket_path() -> Path:
    override = os.environ.get(SOCKET_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/Application Support/NotesCTL/read-broker.sock"


def _recv_exact(connection: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise ParagraphLinkError("Capability Host closed the connection early")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _native_transaction(request: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    path = _socket_path()
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise ParagraphLinkError("Capability Host is unavailable") from exc
    if (
        not stat.S_ISSOCK(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o600
    ):
        raise ParagraphLinkError("Capability Host socket is unsafe")
    payload = {
        "protocolVersion": PROTOCOL_VERSION,
        "operation": "paragraphLinkNative",
        "paragraphLinkRequest": request,
        "queueBudgetSeconds": timeout,
        "privateContract": {
            "version": PRIVATE_PROTOCOL_VERSION,
            "requiredActions": sorted(REQUIRED_PRIVATE_ACTIONS),
        },
        "capabilities": [],
        "outputCapabilities": [],
    }
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        raise ParagraphLinkError("paragraph-link request is too large")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(path))
            connection.sendall(struct.pack("!I", len(encoded)) + encoded)
            (length,) = struct.unpack("!I", _recv_exact(connection, 4))
            if length == 0 or length > MAX_RESPONSE_BYTES:
                raise ParagraphLinkError("Capability Host response has an invalid size")
            response = json.loads(_recv_exact(connection, length).decode("utf-8"))
    except (OSError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParagraphLinkError(f"could not reach Capability Host: {exc}") from exc
    if (
        not isinstance(response, dict)
        or response.get("protocolVersion") != PROTOCOL_VERSION
        or response.get("status") != "ok"
    ):
        raise ParagraphLinkError("Capability Host rejected the paragraph-link request")
    envelope = response.get("paragraphLinkResult")
    if (
        not isinstance(envelope, dict)
        or envelope.get("schemaVersion") != 1
        or envelope.get("ok") is not True
        or not isinstance(envelope.get("result"), dict)
    ):
        raise ParagraphLinkError("Capability Host returned an invalid paragraph-link result")
    return envelope["result"]


class LinkParagraphService:
    """Own registry/network/open work while delegating Notes access to the host."""

    def __init__(self, store: AnchorStore | None = None):
        self.store = store or AnchorStore()

    def heal(
        self,
        anchor_ref: str,
        *,
        settle_seconds: float = 0.0,
        wait_for_operation: bool = True,
    ) -> dict[str, Any]:
        return heal_anchor(
            self.store,
            anchor_ref,
            lambda request: _native_transaction(request, timeout=50.0),
            settle_seconds=settle_seconds,
            wait=wait_for_operation,
        )

    def open(self, anchor_ref: str) -> dict[str, Any]:
        return open_healed(self.heal(anchor_ref))


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        raise SystemExit("Link Service URL entry requires one paragraph anchor")
    LinkParagraphService().open(arguments[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
