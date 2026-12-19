"""Launch bundled native code only while the Capability Host seal is current."""

from __future__ import annotations

import ctypes
import errno
import functools
import os
import re
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

ACTIVE_ENV = "NOTESCTL_CAPABILITY_HOST_ACTIVE"
RUNTIME_ENV = "NOTESCTL_CAPABILITY_RUNTIME"
HOST_CDHASH_ENV = "NOTESCTL_CAPABILITY_HOST_CDHASH"
HOST_APP_ENV = "NOTESCTL_CAPABILITY_HOST_APP"
HOST_EXECUTABLE = "Contents/MacOS/NotesCTL Capability Host"
ALLOWED_RUNTIME_TARGETS = frozenset(
    {
        "bin/notesctl-bridge",
        "bin/notesctl-private",
        "bin/notesctl-transcribe",
        "bin/notesctl-pencilkit",
        "bin/notesctl-paper",
        "bin/notesctl-paperkit-decode",
    }
)
_HOSTED_EVIDENCE_ENV = (ACTIVE_ENV, RUNTIME_ENV, HOST_CDHASH_ENV)
_REQUIRED_HOSTED_ENV = (*_HOSTED_EVIDENCE_ENV, HOST_APP_ENV)
# codesign --verify --deep --strict: every architecture, nested code, and all
# strict checks (bundle structure, symlink targets, sideband data).
_VALIDITY_FLAGS = (1 << 0) | (1 << 3) | (1 << 4) | (1 << 7) | (1 << 9)
_CF_STRING_ENCODING_UTF8 = 0x08000100
REQUIREMENT_FAILED = -67050  # errSecCSReqFailed: valid code, another CDHash


@functools.cache
def _security() -> SimpleNamespace:
    core = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    functions = SimpleNamespace(
        url=core.CFURLCreateFromFileSystemRepresentation,
        string=core.CFStringCreateWithCString,
        release=core.CFRelease,
        code=security.SecStaticCodeCreateWithPath,
        requirement=security.SecRequirementCreateWithString,
        check=security.SecStaticCodeCheckValidity,
    )
    functions.url.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
    functions.url.restype = ctypes.c_void_p
    functions.string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    functions.string.restype = ctypes.c_void_p
    functions.release.argtypes = [ctypes.c_void_p]
    functions.release.restype = None
    for creator in (functions.code, functions.requirement):
        creator.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        creator.restype = ctypes.c_int32
    functions.check.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
    functions.check.restype = ctypes.c_int32
    return functions


def verify_sealed_app(app: Path, expected_cdhash: str) -> int:
    """Validate the app like codesign and require one exact CDHash, in process.

    This is ``codesign --verify --deep --strict -R '=cdhash H"..."'`` through
    Security.framework, without a process launch per protected operation.
    Returns 0 for the expected valid code, REQUIREMENT_FAILED for valid code
    with another CDHash, and another nonzero OSStatus for invalid code.
    """

    if re.fullmatch(r"[0-9a-f]{40}", expected_cdhash) is None:
        raise ValueError("expected CDHash must be 40 lowercase hex digits")
    security = _security()
    path = os.fsencode(app)
    url = security.url(None, path, len(path), True)
    text = security.string(
        None, f'cdhash H"{expected_cdhash}"'.encode("ascii"), _CF_STRING_ENCODING_UTF8
    )
    code = ctypes.c_void_p()
    requirement = ctypes.c_void_p()
    try:
        if not url or not text:
            return -1
        status = security.code(url, 0, ctypes.byref(code))
        if status != 0 or not code.value:
            return status or -1
        status = security.requirement(text, 0, ctypes.byref(requirement))
        if status != 0 or not requirement.value:
            return status or -1
        return security.check(code, _VALIDITY_FLAGS, requirement)
    finally:
        for reference in (requirement.value, code.value, text, url):
            if reference:
                security.release(reference)


def _failure(message: str, target: Path | None = None) -> OSError:
    return OSError(errno.EPERM, message, str(target) if target is not None else None)


def _identity(path: Path, *, executable: bool) -> tuple[int, ...]:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise _failure("sealed native target is unavailable", path) from exc
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise _failure("sealed native target is not a regular file", path)
    if executable and not os.access(path, os.X_OK):
        raise _failure("sealed native target is not executable", path)
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _hosted_execution() -> bool:
    """Recognize direct mode or require one complete hosted identity.

    ``HOST_APP_ENV`` is also the ordinary client's documented app-location
    override, so it is not hosted evidence by itself. Once any host-only marker
    is present, however, falling back to an unchecked direct launch would turn a
    truncated or stale service environment into a seal bypass.
    """

    if not hosted_execution_required():
        return False
    if os.environ.get(ACTIVE_ENV) != "1" or any(
        not os.environ.get(key) for key in _REQUIRED_HOSTED_ENV
    ):
        raise _failure("sealed capability host environment is incomplete")
    return True


def hosted_execution_required() -> bool:
    """Return whether host-only evidence forbids a direct-mode fallback."""

    return any(key in os.environ for key in _HOSTED_EVIDENCE_ENV)


def _sealed_paths(expected_target: str) -> tuple[Path, Path]:
    expected_cdhash = os.environ.get(HOST_CDHASH_ENV, "")
    if re.fullmatch(r"[0-9a-f]{40}", expected_cdhash) is None:
        raise _failure("sealed capability host identity is invalid")
    supplied_runtime = os.environ.get(RUNTIME_ENV, "")
    runtime = Path(supplied_runtime)
    try:
        metadata = runtime.lstat()
        canonical = runtime.resolve(strict=True)
    except OSError as exc:
        raise _failure("sealed capability runtime is unavailable", runtime) from exc
    if (
        not runtime.is_absolute()
        or runtime.name != "CapabilityRuntime"
        or not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or canonical != runtime.absolute()
        or supplied_runtime != str(canonical)
        or runtime.parent.name != "Resources"
        or runtime.parent.parent.name != "Contents"
        or runtime.parent.parent.parent.suffix != ".app"
    ):
        raise _failure("sealed capability runtime path is invalid", runtime)
    app = runtime.parent.parent.parent
    configured_app = os.environ.get(HOST_APP_ENV, "")
    if configured_app != str(app):
        raise _failure("sealed capability host app path is inconsistent", app)
    if expected_target == "host-executable":
        target = app / HOST_EXECUTABLE
    elif expected_target in ALLOWED_RUNTIME_TARGETS:
        target = runtime / expected_target
    else:
        raise _failure("bundled native target is not allowlisted")
    try:
        if target.resolve(strict=True) != target.absolute():
            raise _failure("sealed native target path is not canonical", target)
    except OSError as exc:
        raise _failure("sealed native target is unavailable", target) from exc
    return app, target


def _verify_app(app: Path, expected_cdhash: str) -> None:
    try:
        status = verify_sealed_app(app, expected_cdhash)
    except (OSError, ValueError) as exc:
        raise _failure("sealed capability host verification failed", app) from exc
    if status != 0:
        raise _failure("sealed capability host identity changed", app)


def run_bundled_native(
    command: Sequence[str | os.PathLike[str]],
    *,
    expected_target: str,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Run one allowlisted native target, verifying only in hosted execution."""

    if not _hosted_execution():
        return subprocess.run(command, **kwargs)
    if not command:
        raise _failure("bundled native command is empty")
    if kwargs.get("shell") or kwargs.get("executable") is not None:
        raise _failure("sealed native launch cannot override its executable")
    try:
        frozen_command = tuple(os.fspath(argument) for argument in command)
    except TypeError as exc:
        raise _failure("bundled native command contains an invalid argument") from exc
    if any(not isinstance(argument, str) for argument in frozen_command):
        raise _failure("bundled native command contains an invalid argument")
    app, target = _sealed_paths(expected_target)
    supplied = frozen_command[0]
    if supplied != str(target):
        raise _failure(
            "bundled native command does not match its sealed target",
            Path(supplied),
        )
    before = _identity(target, executable=True)
    host_before = _identity(app / HOST_EXECUTABLE, executable=True)
    _verify_app(app, os.environ[HOST_CDHASH_ENV])
    rechecked_app, rechecked_target = _sealed_paths(expected_target)
    if rechecked_app != app or rechecked_target != target:
        raise _failure("sealed native target changed during verification", target)
    if _identity(target, executable=True) != before or _identity(
        app / HOST_EXECUTABLE, executable=True
    ) != host_before:
        raise _failure("sealed native target changed during verification", target)
    return subprocess.run(frozen_command, **kwargs)
