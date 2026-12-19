"""File arguments for the attachment tools (the MCP Files extension, an experimental draft).

A client that declares ``io.modelcontextprotocol/files`` fills the ``file``
argument with the file's name, type, and size. The bytes travel one of two ways:

* Inline, as base64 in ``file.data``, up to ``MAX_UPLOAD_BYTES``. Every transport takes this.
* Over the HTTP endpoint, up to the 64 MiB attachment limit:

  1. The first call has no bytes. The server answers ``input_required`` with a
     ``requestState`` and the address to upload to, and runs nothing.
  2. The client PUTs the bytes there with its bearer token.
  3. The client repeats the call with ``requestState``. The server checks the
     state, the arguments, and the bytes, uses the state up, and runs the tool.

The endpoint is one process with one token, so a pending upload is a record in
memory and ``requestState`` is its random name. Bytes wait in a temporary file
with no name on disk, so nothing is left behind when the call uses it, the state
expires, or the server stops, however it stops.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import IO, Any, BinaryIO

from ..attachment_policy import validate_attachment_filename
from . import FILES_EXTENSION
from .attachments import MAX_ATTACHMENT_BYTES, MAX_UPLOAD_BYTES, ONE_SOURCE, UPLOADED_FILE
from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .protocol import ProtocolContext, missing_capability

UPLOAD_WINDOW = 30 * 60  # seconds in which an upload may start
STATE_WINDOW = 60 * 60  # longer, so an upload that starts late can still finish and be used
MAX_PENDING = 16
UPLOAD_PATH = re.compile(r"^(?:/[A-Za-z0-9._~-]+)*?/uploads/([A-Za-z0-9_-]{16,64})$")
_CHUNK = 1024 * 1024

FILE_INPUT = {
    "type": "object",
    "description": "The file to attach, sent by the app. At most 3 MiB inside the call, or 64 MiB as an upload to the Tailscale endpoint.",
    "x-mcp-file": {"maxSize": MAX_ATTACHMENT_BYTES},
    "properties": {
        "id": {"type": "string", "minLength": 1, "maxLength": 128},
        "name": {"type": "string"},
        "mimeType": {"type": "string"},
        "size": {"type": "integer", "minimum": 0},
        "digest": {
            "type": "object",
            "properties": {"algorithm": {"const": "sha-256"}, "value": {"type": "string"}},
            "required": ["algorithm", "value"],
        },
        "data": {"type": "string"},
    },
    "required": ["id", "mimeType", "size"],
}


class UploadError(ValueError):
    """The file cannot be used. Reported as a failed tool call that ran nothing."""


@dataclass
class PendingUpload:
    call: str  # fingerprint of the tool and arguments the upload belongs to
    upload_id: str
    size: int
    upload_until: float
    expires: float
    timer: threading.Timer | None = None
    receiving: bool = False
    file: IO[bytes] | None = None  # set once every byte has arrived


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _canonical(value: Any) -> Any:
    """Arguments with equal JSON values get equal text: 5 and 5.0 are the same number."""

    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _fingerprint(tool: str, arguments: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([tool, _canonical(arguments)], sort_keys=True).encode("utf-8")).hexdigest()


def _bad_state() -> JsonRpcError:
    return JsonRpcError(INVALID_PARAMS, "requestState is unknown, expired, already used, or belongs to another call")


class Uploads:
    """Turns a ``file`` argument into bytes, asking the client to upload them when the transport can take them."""

    def __init__(self, *, out_of_band: bool) -> None:
        self.out_of_band = out_of_band  # only the HTTP endpoint has an address to upload to
        self._pending: dict[str, PendingUpload] = {}
        self._lock = threading.Lock()

    @property
    def settings(self) -> dict[str, Any]:
        """The Files settings ``server/discover`` advertises."""

        return {"maxInlineBytes": MAX_UPLOAD_BYTES, **({"upload": {}} if self.out_of_band else {})}

    def resolve(
        self, tool: str, arguments: dict[str, Any], request_state: Any, context: ProtocolContext
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Return the arguments with the file's bytes in place, or an upload request to send back instead.

        Raises UploadError for a file the tool cannot use, and JsonRpcError for
        a request the extension answers with a protocol error.
        """

        if request_state is not None:
            return self._redeem(tool, arguments, request_state), None
        file = arguments.get("file")
        if file is None:
            return arguments, None
        if arguments.get("mac_path") is not None or arguments.get("data_base64") is not None:
            raise JsonRpcError(INVALID_PARAMS, ONE_SOURCE)  # before asking for bytes the call cannot use
        _check_shape(file)
        filename = _filename(file, arguments)
        if file["size"] == 0:
            raise UploadError("The file is empty. Nothing was attached.")
        if file["size"] > MAX_ATTACHMENT_BYTES:
            raise UploadError(f"The file is {file['size']} bytes. NotesCTL attaches files of up to {MAX_ATTACHMENT_BYTES} bytes.")
        if "data" in file:
            return _with_upload(arguments, filename, _decode(file)), None
        if not self.out_of_band or not context.is_modern:
            raise UploadError(
                f"The file's bytes are missing. This connection takes files of up to {MAX_UPLOAD_BYTES} bytes inside the "
                "call. For a file already on the Mac, pass mac_path instead."
            )
        if not isinstance((context.files or {}).get("upload"), dict):
            raise missing_capability(FILES_EXTENSION, {"upload": {}})
        return arguments, self._request_upload(tool, arguments, file)

    def receive(self, upload_id: str, length: int, stream: BinaryIO) -> tuple[int, str]:
        """Store one PUT body; return an HTTP status and a short message. A failed upload may be sent again."""

        with self._lock:
            pending = next((item for item in self._pending.values() if item.upload_id == upload_id), None)
            if pending is None or pending.upload_until < time.time():
                return 404, "No upload is expected at this address, or it expired."
            if pending.receiving or pending.file is not None:
                return 409, "This address takes one upload."
            if length != pending.size:
                return 400, f"This upload must be exactly {pending.size} bytes."
            pending.receiving = True
        try:
            file = _store(length, stream)
        except OSError as exc:
            with self._lock:
                pending.receiving = False
            return 400, f"The upload did not finish: {exc.strerror or exc}"
        with self._lock:
            pending.receiving, pending.file = False, file
        return 201, "Stored."

    def close(self) -> None:
        with self._lock:
            states = list(self._pending)
        for state in states:
            self._discard(state)

    def _request_upload(self, tool: str, arguments: dict[str, Any], file: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        state = secrets.token_urlsafe(32)
        pending = PendingUpload(
            call=_fingerprint(tool, arguments), upload_id=secrets.token_urlsafe(24), size=file["size"],
            upload_until=now + UPLOAD_WINDOW, expires=now + STATE_WINDOW,
        )
        pending.timer = threading.Timer(STATE_WINDOW, self._discard, [state])
        pending.timer.daemon = True
        with self._lock:
            if len(self._pending) >= MAX_PENDING:
                raise UploadError("Too many uploads are waiting for their files. Finish one of them, or try again in an hour.")
            self._pending[state] = pending
        pending.timer.start()
        target = {
            "fileId": file["id"],
            "path": f"/uploads/{pending.upload_id}",
            "method": "PUT",
            "headers": {"Content-Type": "application/octet-stream"},
            "credentials": "include",
            "expiresAt": datetime.fromtimestamp(pending.upload_until, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return {"resultType": "input_required", "requestState": state, "_meta": {FILES_EXTENSION: {"uploads": [target]}}}

    def _redeem(self, tool: str, arguments: dict[str, Any], request_state: Any) -> dict[str, Any]:
        """Check a repeated call in the extension's order: state, call, bytes. Only then use the state up."""

        # One lock from the first check to the last: attaching twice would leave two copies in the note.
        with self._lock:
            pending = self._pending.get(request_state) if isinstance(request_state, str) else None
            if pending is None or pending.expires < time.time() or pending.call != _fingerprint(tool, arguments):
                raise _bad_state()
            if pending.file is None:
                raise UploadError("The file's bytes have not arrived, so nothing was attached.")
            file = arguments["file"]
            pending.file.seek(0)
            raw = pending.file.read()
            _check_bytes(file, raw)
            del self._pending[request_state]
        self._remove(pending)
        return _with_upload(arguments, _filename(file, arguments), raw)

    def _discard(self, state: str) -> None:
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is not None:
            self._remove(pending)

    @staticmethod
    def _remove(pending: PendingUpload) -> None:
        if pending.timer is not None:
            pending.timer.cancel()
        if pending.file is not None:
            pending.file.close()


def _check_shape(file: dict[str, Any]) -> None:
    """Refuse a ``file`` that does not match FILE_INPUT."""

    def require(valid: bool, message: str) -> None:
        if not valid:
            raise JsonRpcError(INVALID_PARAMS, f"Argument file{message}")

    unknown = sorted(set(file) - set(FILE_INPUT["properties"]))
    require(not unknown, f" has an unknown field: {', '.join(unknown)}")
    require(isinstance(file.get("id"), str) and 1 <= len(file["id"]) <= 128, ".id must be 1 to 128 characters")
    require(isinstance(file.get("mimeType"), str), ".mimeType must be a string")
    size = file.get("size")
    require(isinstance(size, int) and not isinstance(size, bool) and size >= 0, ".size must be a whole number of bytes")
    require("name" not in file or isinstance(file["name"], str), ".name must be a string")
    digest = file.get("digest")
    require(
        "digest" not in file
        or (isinstance(digest, dict) and digest.get("algorithm") == "sha-256" and isinstance(digest.get("value"), str)),
        ".digest must be {\"algorithm\": \"sha-256\", \"value\": ...}",
    )


def _filename(file: dict[str, Any], arguments: dict[str, Any]) -> str:
    """The attachment's name: ``filename`` if given, else the file's own name without any folders."""

    name = arguments.get("filename") or re.split(r"[/\\]", file.get("name") or "")[-1]
    if not name:
        raise UploadError("The file has no name. Pass filename, including its extension.")
    try:
        return validate_attachment_filename(name, label="filename")
    except ValueError as exc:
        raise UploadError(str(exc)) from exc


def _decode(file: dict[str, Any]) -> bytes:
    try:
        raw = base64.b64decode(file["data"], validate=True)
    except (binascii.Error, TypeError, ValueError):
        raise UploadError("The file's data is not valid base64.") from None
    if len(raw) > MAX_UPLOAD_BYTES:
        raise UploadError(f"The file's data is over the {MAX_UPLOAD_BYTES}-byte limit for a file inside the call.")
    _check_bytes(file, raw)
    return raw


def _check_bytes(file: dict[str, Any], raw: bytes) -> None:
    if len(raw) != file["size"]:
        raise UploadError(f"The file arrived as {len(raw)} bytes, not the {file['size']} it declared.")
    if "digest" in file and _b64url(hashlib.sha256(raw).digest()) != file["digest"]["value"].rstrip("="):
        raise UploadError("The file does not match its SHA-256 digest.")


def _with_upload(arguments: dict[str, Any], filename: str, raw: bytes) -> dict[str, Any]:
    rest = {key: value for key, value in arguments.items() if key != "file"}
    return {**rest, "filename": filename, UPLOADED_FILE: raw}


def _store(length: int, stream: BinaryIO) -> IO[bytes]:
    """Copy exactly ``length`` bytes into an unnamed temporary file."""

    file = tempfile.TemporaryFile(prefix="notesctl-mcp-upload-")  # noqa: SIM115 - the pending upload owns it
    try:
        remaining = length
        while remaining:
            chunk = stream.read(min(_CHUNK, remaining))
            if not chunk:
                raise OSError("the connection closed early")
            file.write(chunk)
            remaining -= len(chunk)
    except BaseException:
        file.close()
        raise
    return file
