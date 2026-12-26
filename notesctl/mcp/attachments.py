"""Stage the file an MCP attachment tool call names.

A call names its file one of three ways, and the argument name says which:
``mac_path`` is a file already on the Mac that runs NotesCTL, never a path on
the client's own device; ``data_base64`` is bytes the model sent in the call;
and ``file`` is a file the app itself sends (see uploads.py, which checks it and
hands its bytes over as ``UPLOADED_FILE``). Either way the bytes are checked and
copied once into a private temporary file. The CLI then opens that copy and hands it to the Capability
Host as a file descriptor, so the file that passed these checks is the file
that gets attached, even if the original changes afterwards.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import fcntl
import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .. import preferences
from ..attachment_policy import validate_attachment_filename
from .jsonrpc import INVALID_PARAMS, JsonRpcError

STAGING_PREFIX = "notesctl-mcp-attach-"
MAX_ATTACHMENT_BYTES = 64 * 1024 * 1024
MAX_UPLOAD_BYTES = 3 * 1024 * 1024  # inside one call, as base64; jsonrpc.MAX_MESSAGE_BYTES leaves room for it
UPLOADED_FILE = "_uploaded_file"  # set by uploads.py, never by a client (schemas reject unknown keys)
# How long a file may take to open before the call gives up on it.
OPEN_TIMEOUT = 15.0
OPEN_TIMED_OUT = (
    "The Mac did not open the file in time, and nothing was changed. macOS is probably asking on that Mac's screen "
    "whether NotesCTL (shown as python3.13) may access files in that folder. Click Allow there, then try again."
)
ONE_SOURCE = "Pass exactly one file source: mac_path, data_base64, or file"
_CHUNK = 1024 * 1024
_MAXPATHLEN = 1024


def _invalid(message: str) -> JsonRpcError:
    return JsonRpcError(INVALID_PARAMS, message)


def _descriptor_path(descriptor: int) -> str:
    """The path macOS records for an open file: symlinks resolved, letter case as stored."""

    buffer = fcntl.fcntl(descriptor, fcntl.F_GETPATH, bytes(_MAXPATHLEN))
    return os.fsdecode(buffer.split(b"\0", 1)[0])


def allowed_roots(near: str) -> Iterator[str]:
    """Resolved paths of the mcp.attach-roots folders that exist, spelled as macOS stores them.

    Opening a folder is what makes macOS ask about it, so each one is opened
    only when the caller gets to it, and the folders that contain ``near`` come first.
    """

    def is_elsewhere(root: str) -> bool:
        return not f"{near}/".casefold().startswith(f"{root.rstrip('/')}/".casefold())

    expanded_roots = [os.path.expanduser(str(entry)) for entry in preferences.get(preferences.MCP_ATTACH_ROOTS) or []]
    for expanded in sorted(expanded_roots, key=lambda root: is_elsewhere(os.path.realpath(root))):
        if not os.path.isabs(expanded):
            continue
        try:
            descriptor = os.open(expanded, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            real = _descriptor_path(descriptor)
        finally:
            os.close(descriptor)
        if real and real != os.sep:
            yield real


def _check_allowed(real_path: str, label: str = "mac_path", *, folder: bool = False) -> None:
    """Refuse a path outside mcp.attach-roots; a ``folder`` may be one of the roots itself."""

    for root in allowed_roots(real_path):
        if os.path.commonpath([real_path, root]) != root or (real_path == root and not folder):
            continue
        relative = os.path.relpath(real_path, root)
        hidden = [part for part in relative.split(os.sep) if part.startswith(".") and relative != os.curdir]
        if hidden:
            raise _invalid(f"{label} must not be inside a hidden file or folder")
        return
    raise _invalid(
        f"{label} is outside the folders MCP tools may use. Allowed: "
        + (", ".join(preferences.get(preferences.MCP_ATTACH_ROOTS) or []) or "none")
        + ". Change them with `notesctl config set mcp.attach-roots ...` on the Mac."
    )


def _within_deadline(work: Callable[[], Any], discard: Callable[[Any], None] = lambda _result: None) -> Any:
    """Return ``work()``, or stop waiting for it after ``OPEN_TIMEOUT`` seconds.

    macOS can ask, once per folder, whether this program may open files in
    Desktop, Documents, or Downloads. Until someone answers, the first open
    there blocks and cannot be cancelled, so it runs on its own thread. A
    result that arrives after the deadline goes to ``discard`` and nowhere else.
    """

    lock = threading.Lock()
    finished = threading.Event()
    state: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome = {"result": work()}
        except BaseException as exc:  # noqa: BLE001 - raised again in the caller
            outcome = {"error": exc}
        with lock:
            if not state.get("abandoned"):
                state.update(outcome)
                finished.set()
                return
        if "result" in outcome:
            discard(outcome["result"])

    threading.Thread(target=run, name="notesctl-mcp-open", daemon=True).start()
    finished.wait(OPEN_TIMEOUT)
    with lock:
        if not finished.is_set():
            state["abandoned"] = True
            raise _invalid(OPEN_TIMED_OUT)
    if "error" in state:
        raise state["error"]
    return state["result"]


def check_run_path(value: str, label: str, *, folder: bool = False) -> None:
    """Refuse a notesctl_run file or folder argument outside mcp.attach-roots.

    The path may not exist yet (an export target), so its existing parts are
    resolved and the rest is taken as written. It must be absolute: the CLI
    reads a relative or ``~`` path against its own working directory.
    """

    if not value or not os.path.isabs(value):
        raise _invalid(f"{label} must be an absolute path inside the mcp.attach-roots folders")
    _within_deadline(lambda: _check_allowed(os.path.realpath(value), label, folder=folder))


def _open_mac_path(path: str) -> int:
    # Check the folder before opening, so a path outside the allowed folders gets
    # one answer whether or not it exists. The last part is not resolved: the
    # open below refuses a symbolic link, and the open file is checked again.
    _check_allowed(os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)))
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _invalid("mac_path must not be a symbolic link") from exc
        raise _invalid(f"Cannot open mac_path: {exc.strerror or exc}") from exc
    try:
        _check_allowed(_descriptor_path(descriptor))
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _read_mac_path(path: str) -> bytes:
    if not os.path.isabs(path):
        raise _invalid("mac_path must be an absolute path on the Mac that runs NotesCTL")
    descriptor = _within_deadline(lambda: _open_mac_path(path), discard=os.close)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise _invalid("mac_path must be a regular file")
        if before.st_size > MAX_ATTACHMENT_BYTES:
            raise _invalid(f"mac_path is larger than the {MAX_ATTACHMENT_BYTES}-byte attachment limit")
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(descriptor, _CHUNK)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_ATTACHMENT_BYTES:
                raise _invalid(f"mac_path is larger than the {MAX_ATTACHMENT_BYTES}-byte attachment limit")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        if size != before.st_size or (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise _invalid("mac_path changed while it was being read; try again")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _decode_upload(value: str) -> bytes:
    try:
        data = base64.b64decode("".join(value.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise _invalid("data_base64 is not valid base64") from exc
    if len(data) > MAX_UPLOAD_BYTES:
        raise _invalid(f"data_base64 decodes to more than the {MAX_UPLOAD_BYTES}-byte upload limit")
    return data


def _remove_old_copies() -> None:
    """Delete copies left by a server that was killed. A live call never holds one for a day."""

    for directory in Path(tempfile.gettempdir()).glob(STAGING_PREFIX + "*"):
        with contextlib.suppress(OSError):
            if directory.lstat().st_mtime < time.time() - 86_400:
                shutil.rmtree(directory, ignore_errors=True)


@contextlib.contextmanager
def staged_attachment(arguments: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield the private copy as ``path`` plus its ``filename``; delete it afterwards."""

    mac_path = arguments.get("mac_path")
    upload = arguments.get("data_base64")
    received = arguments.get(UPLOADED_FILE)
    if sum(source is not None for source in (mac_path, upload, received)) != 1:
        raise _invalid(ONE_SOURCE)
    filename = arguments.get("filename")
    if received is not None:
        data = received
    elif upload is not None:
        if not filename:
            raise _invalid("data_base64 needs filename, including its extension")
        data = _decode_upload(str(upload))
    else:
        data = _read_mac_path(str(mac_path))
        filename = filename or os.path.basename(str(mac_path))
    try:
        validate_attachment_filename(str(filename), label="filename")
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    if not data:
        raise _invalid("The attachment file is empty")

    _remove_old_copies()
    directory = tempfile.mkdtemp(prefix=STAGING_PREFIX)
    try:
        path = os.path.join(directory, "attachment")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view):]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        yield {"path": path, "filename": str(filename)}
    finally:
        shutil.rmtree(directory, ignore_errors=True)
