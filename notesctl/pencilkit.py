"""Bridge to the compiled ``notesctl-pencilkit`` helper (PencilKit decode).

Apple Notes stores freehand drawings (``com.apple.drawing.2``) as a native
``PKDrawing`` blob in ``ZICCLOUDSYNCINGOBJECT.ZMERGEABLEDATA1``. Pure Python
cannot parse that format, so :func:`decode_blob` hands the blob to a small
PencilKit helper, which returns structured strokes (per-stroke ink type, RGBA
color, width, and point path).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from .runtime import resolve_binary_path
from .sealed_runtime import run_bundled_native

HELPER_NAME = "notesctl-pencilkit"
DEFAULT_TIMEOUT = 30
MAX_DRAWING_BLOB_BYTES = 64 * 1024 * 1024
MAX_DRAWING_OUTPUT_BYTES = 128 * 1024 * 1024


class PencilKitError(RuntimeError):
    pass


def helper_path() -> Path | None:
    return resolve_binary_path(__file__, HELPER_NAME, "NOTESCTL_PENCILKIT_PATH")


def available() -> bool:
    return bool(helper_path())


def _run(in_bytes: bytes, timeout: int) -> bytes:
    """Decode one drawing with the helper and return its JSON bytes."""
    path = helper_path()
    if not path:
        raise PencilKitError(
            "notesctl-pencilkit helper is not installed. Compile it with:\n"
            "NATIVE_ARCH=$(uname -m)\n"
            'COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"\n'
            'clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O '
            "-framework Foundation -framework AppKit -framework PencilKit "
            "-o notesctl-pencilkit notesctl-pencilkit.m"
        )
    with tempfile.TemporaryDirectory() as tmp:
        in_path = Path(tmp) / "in"
        out_path = Path(tmp) / "out"
        in_path.write_bytes(in_bytes)
        try:
            proc = run_bundled_native(
                [str(path), "decode", str(in_path), str(out_path)],
                expected_target="bin/notesctl-pencilkit",
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise PencilKitError(f"{HELPER_NAME} timed out after {timeout}s") from exc
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            raise PencilKitError(err or f"{HELPER_NAME} decode failed (exit {proc.returncode})")
        if out_path.exists() and out_path.stat().st_size > MAX_DRAWING_OUTPUT_BYTES:
            raise PencilKitError(
                f"{HELPER_NAME} output exceeds the {MAX_DRAWING_OUTPUT_BYTES}-byte limit"
            )
        return out_path.read_bytes() if out_path.exists() else b""


def decode_blob(blob: bytes, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Decode a ``PKDrawing`` blob into ``{"strokeCount": N, "strokes": [...]}``."""
    if not blob:
        raise PencilKitError("empty drawing blob")
    if len(blob) > MAX_DRAWING_BLOB_BYTES:
        raise PencilKitError(
            f"drawing blob exceeds the {MAX_DRAWING_BLOB_BYTES}-byte limit"
        )
    out = _run(blob, timeout)
    try:
        return json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PencilKitError("pencilkit decode returned invalid JSON") from exc
