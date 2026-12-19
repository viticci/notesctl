"""Bounded client for the unprivileged native pasteboard reader."""

from __future__ import annotations

import base64
import binascii
import json
import os
import selectors
import subprocess
import time
from dataclasses import dataclass

from .attachment_policy import validate_attachment_filename
from .runtime import resolve_binary_path

MAX_PASTEBOARD_BYTES = 8 * 1024 * 1024
MAX_HELPER_OUTPUT = 12 * 1024 * 1024


class PasteboardClientError(ValueError):
    pass


@dataclass(frozen=True)
class PasteboardItem:
    filename: str
    uti: str
    data: bytes | None = None
    file_path: str | None = None


def _run_bounded(helper: str) -> tuple[int, bytes, bytes]:
    process = subprocess.Popen(
        [helper],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8"},
    )
    assert process.stdout is not None and process.stderr is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    selector.register(process.stderr, selectors.EVENT_READ)
    output = {
        process.stdout.fileno(): bytearray(),
        process.stderr.fileno(): bytearray(),
    }
    deadline = time.monotonic() + 10
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PasteboardClientError("pasteboard helper timed out")
            for key, _mask in selector.select(min(remaining, 0.25)):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output[key.fd].extend(chunk)
                if sum(len(value) for value in output.values()) > MAX_HELPER_OUTPUT:
                    raise PasteboardClientError("pasteboard helper output is too large")
        code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
        return (
            code,
            bytes(output[process.stdout.fileno()]),
            bytes(output[process.stderr.fileno()]),
        )
    except BaseException:
        process.kill()
        process.wait()
        raise
    finally:
        selector.close()
        process.stdout.close()
        process.stderr.close()


def read_pasteboard() -> PasteboardItem:
    helper = resolve_binary_path(
        __file__, "notesctl-pasteboard", "NOTESCTL_PASTEBOARD_PATH"
    )
    if not helper or not helper.is_file() or not os.access(helper, os.X_OK):
        raise PasteboardClientError("notesctl-pasteboard helper is unavailable")
    try:
        returncode, stdout, stderr = _run_bounded(str(helper))
    except OSError as exc:
        raise PasteboardClientError(f"could not read pasteboard: {exc}") from exc
    try:
        payload = json.loads(stdout)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PasteboardClientError(
            "pasteboard helper returned malformed JSON"
        ) from exc
    if (
        returncode != 0
        or not isinstance(payload, dict)
        or payload.get("status") != "ok"
    ):
        message = payload.get("message") if isinstance(payload, dict) else None
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise PasteboardClientError(message or detail or "pasteboard helper failed")
    filename, uti, kind = (
        payload.get("filename"),
        payload.get("uti"),
        payload.get("kind"),
    )
    if (
        not isinstance(filename, str)
        or not filename
        or not isinstance(uti, str)
        or not uti
    ):
        raise PasteboardClientError("pasteboard helper metadata is malformed")
    try:
        validate_attachment_filename(filename, label="pasteboard filename")
    except ValueError as exc:
        raise PasteboardClientError(str(exc)) from exc
    if len(uti.encode("utf-8")) > 512 or "\0" in uti:
        raise PasteboardClientError("pasteboard helper metadata is malformed")
    if kind == "file" and isinstance(payload.get("filePath"), str):
        file_path = payload["filePath"]
        if (
            not os.path.isabs(file_path)
            or len(file_path.encode("utf-8")) > 4096
            or "\0" in file_path
        ):
            raise PasteboardClientError("pasteboard helper file path is malformed")
        return PasteboardItem(filename=filename, uti=uti, file_path=payload["filePath"])
    if kind == "data" and isinstance(payload.get("dataBase64"), str):
        try:
            data = base64.b64decode(payload["dataBase64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PasteboardClientError("pasteboard helper data is malformed") from exc
        if len(data) > MAX_PASTEBOARD_BYTES:
            raise PasteboardClientError("pasteboard data exceeds 8 MiB")
        return PasteboardItem(filename=filename, uti=uti, data=data)
    raise PasteboardClientError("pasteboard helper payload is malformed")
