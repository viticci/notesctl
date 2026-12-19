"""Decode Apple Notes ``com.apple.paper`` drawing attachments from on-disk bundles.

Paper drawings store their CRDT payload under ``Paper/Bundles/<identifier>.bundle``
and ship a raster preview at ``FallbackImages/<identifier>/<generation>/FallbackImage.png``.

Full System Paper extraction uses the optional macOS-27
``notesctl-paperkit-decode`` Swift helper (NotesShared
``ICSystemPaperDrawingsHelper`` + PaperKit). A target-26 legacy helper can also
best-effort recover embedded PKDrawing strokes from compatible reference rows;
that per-attachment result is explicitly marked incomplete. When neither path
recovers vector data, the fallback PNG is always surfaced.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import platform
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Any

from .drawing_svg import drawing_to_svg
from .runtime import resolve_binary_path, resolve_store_path
from .sealed_runtime import run_bundled_native
from .store import NotesStore, account_asset_root, confined_path, safe_path_component

PAPER_UTI = "com.apple.paper"
LEGACY_HELPER_NAME = "notesctl-paper"
LEGACY_DECODE_PATH = "legacy-pkdrawing-reference"
PAPERKIT_DECODE_HELPER = "notesctl-paperkit-decode"
PAPERKIT_MINIMUM_MACOS_MAJOR = 27
DEFAULT_TIMEOUT = 60
# NotesCTL authors at most 4,096 strokes. Paper stores four CRDT Reference rows
# per authored stroke plus three document rows, as verified against the largest
# supported authoring receipt. Keep assets on their own, tighter row budget.
MAX_AUTHORED_STROKES = 4_096
MAX_REFERENCE_ROWS_PER_STROKE = 4
MAX_BUNDLE_METADATA_REFERENCE_ROWS = 3
MAX_BUNDLE_REFERENCE_ROWS = (
    MAX_AUTHORED_STROKES * MAX_REFERENCE_ROWS_PER_STROKE
    + MAX_BUNDLE_METADATA_REFERENCE_ROWS
)
MAX_BUNDLE_ASSET_ROWS = 10_000
MAX_RASTER_AXIS = 8_192
MAX_RASTER_PIXELS = 16_777_216
MAX_FALLBACK_IMAGE_BYTES = 64 * 1024 * 1024


class PaperError(RuntimeError):
    pass


def legacy_helper_path() -> Path | None:
    return resolve_binary_path(__file__, LEGACY_HELPER_NAME, "NOTESCTL_PAPER_PATH")


def paperkit_decode_path() -> Path | None:
    return resolve_binary_path(__file__, PAPERKIT_DECODE_HELPER, "NOTESCTL_PAPERKIT_DECODE_PATH")


def _runtime_macos_major() -> int | None:
    if sys.platform != "darwin":
        return None
    version = platform.mac_ver()[0]
    if not version:
        return None
    try:
        return int(version.split(".", 1)[0])
    except ValueError:
        return None


def _paperkit_decode_supported() -> bool:
    major = _runtime_macos_major()
    return major is not None and major >= PAPERKIT_MINIMUM_MACOS_MAJOR


def paper_bundle_path(
    store_dir: Path,
    account_identifier: str,
    attachment_identifier: str,
) -> Path | None:
    account_dir = account_asset_root(store_dir, account_identifier)
    attachment_id = safe_path_component(attachment_identifier)
    if account_dir is None or attachment_id is None:
        return None
    return confined_path(
        account_dir / "Paper" / "Bundles" / f"{attachment_id}.bundle",
        account_dir,
    )


def resolve_fallback_image(
    store_dir: Path,
    account_identifier: str,
    attachment_identifier: str,
) -> Path | None:
    """Return the newest ``FallbackImage.png`` (or ``.jpg``) for a paper attachment."""
    account_dir = account_asset_root(store_dir, account_identifier)
    attachment_id = safe_path_component(attachment_identifier)
    if account_dir is None or attachment_id is None:
        return None
    base = confined_path(account_dir / "FallbackImages" / attachment_id, account_dir)
    if base is None:
        return None
    if not base.is_dir():
        return None

    candidates: list[Path] = []
    for raw_gen_dir in sorted(base.iterdir()):
        gen_dir = confined_path(raw_gen_dir, account_dir)
        if gen_dir is None or not gen_dir.is_dir():
            continue
        for name in ("FallbackImage.png", "FallbackImage.jpg"):
            path = confined_path(gen_dir / name, account_dir)
            if path is not None and path.is_file():
                candidates.append(path)

    for name in ("FallbackImage.png", "FallbackImage.jpg"):
        path = confined_path(base / name, account_dir)
        if path is not None and path.is_file():
            candidates.append(path)

    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def png_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(24)
    except OSError:
        return None
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    width, height = struct.unpack(">II", header[16:24])
    if (
        width == 0
        or height == 0
        or width > MAX_RASTER_AXIS
        or height > MAX_RASTER_AXIS
        or width * height > MAX_RASTER_PIXELS
    ):
        return None
    return int(width), int(height)


def confined_bundle_database_path(bundle_path: Path) -> Path | None:
    """Return Paper's database only when it is a real file inside the bundle.

    The bundle path is Notes-database-derived. A crafted copied store can still
    place a symlink at ``Database/data.sqlite3``; neither Python nor a native
    helper may follow that link outside the account-owned bundle.
    """
    try:
        bundle_root = bundle_path.resolve(strict=True)
        if not bundle_root.is_dir() or bundle_path.is_symlink():
            return None
        raw_database = bundle_root / "Database" / "data.sqlite3"
        if raw_database.is_symlink():
            return None
        database = confined_path(raw_database, bundle_root)
        if database is None or not database.is_file():
            return None
        return database
    except (OSError, RuntimeError):
        return None


def read_bundle_sqlite_meta(bundle_path: Path) -> dict[str, Any]:
    """Pure-Python introspection of a paper bundle CRDT database."""
    db_path = confined_bundle_database_path(bundle_path)
    meta: dict[str, Any] = {
        "bundlePath": str(bundle_path),
        "databasePath": str(db_path) if db_path is not None else None,
        "databaseExists": db_path is not None,
        "referenceCount": 0,
        "assetCount": 0,
        "crdtReferenceCount": 0,
        "largestReferenceBytes": 0,
    }
    if db_path is None:
        return meta

    conn = sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "Reference" in tables:
            # Only the four-byte CRDT signature is needed. Avoid materializing
            # every bundle blob merely to compute metadata, and stop before a
            # crafted bundle can amplify into unbounded Python objects.
            reference_count, largest_reference, crdt_reference_count = conn.execute(
                """
                SELECT COUNT(*),
                       COALESCE(MAX(length(Data)), 0),
                       COALESCE(SUM(substr(Data, 1, 4) = X'63726474'), 0)
                FROM (SELECT Data FROM Reference LIMIT ?)
                """,
                (MAX_BUNDLE_REFERENCE_ROWS + 1,),
            ).fetchone()
            if reference_count > MAX_BUNDLE_REFERENCE_ROWS:
                raise PaperError(
                    "paper bundle exceeds the "
                    f"{MAX_BUNDLE_REFERENCE_ROWS}-reference limit"
                )
            meta["referenceCount"] = int(reference_count)
            meta["largestReferenceBytes"] = int(largest_reference)
            meta["crdtReferenceCount"] = int(crdt_reference_count)
        if "Assets" in tables:
            (asset_count,) = conn.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM Assets LIMIT ?)",
                (MAX_BUNDLE_ASSET_ROWS + 1,),
            ).fetchone()
            if asset_count > MAX_BUNDLE_ASSET_ROWS:
                raise PaperError(
                    "paper bundle exceeds the "
                    f"{MAX_BUNDLE_ASSET_ROWS}-asset limit"
                )
            meta["assetCount"] = int(asset_count)
    finally:
        conn.close()
    return meta


def _stroke_transform(value: Any) -> tuple[float, ...] | None:
    """Return a PKStroke transform [a, b, c, d, tx, ty] that moves points.

    Identity, missing, and malformed transforms return None.
    """

    if not isinstance(value, list) or len(value) != 6:
        return None
    if not all(isinstance(item, (int, float)) and math.isfinite(item) for item in value):
        return None
    transform = tuple(float(item) for item in value)
    return None if transform == (1.0, 0.0, 0.0, 1.0, 0.0, 0.0) else transform


def _element_to_legacy_stroke(element: dict[str, Any]) -> dict[str, Any] | None:
    if element.get("type") != "stroke":
        return None
    color = element.get("color") or [0, 0, 0, 1]
    # PKStrokePath points are local to the stroke; its transform places them
    # in the drawing and scales the rendered width.
    transform = _stroke_transform(element.get("transform"))
    scale = 1.0
    if transform is not None:
        scale = math.sqrt(abs(transform[0] * transform[3] - transform[1] * transform[2]))
    points = []
    for pt in element.get("points") or []:
        x = pt.get("x", 0)
        y = pt.get("y", 0)
        width = pt.get("size", element.get("width", 1))
        if transform is not None:
            a, b, c, d, tx, ty = transform
            x, y = a * x + c * y + tx, b * x + d * y + ty
            width *= scale
        points.append(
            {
                "x": x,
                "y": y,
                "width": width,
                "opacity": pt.get("opacity", color[3] if len(color) > 3 else 1),
                "force": pt.get("force"),
            }
        )
    width = element.get("width", 1)
    return {
        "inkType": element.get("ink") or "pen",
        "color": {
            "red": int(round(float(color[0]) * 255)),
            "green": int(round(float(color[1]) * 255)),
            "blue": int(round(float(color[2]) * 255)),
            "alpha": float(color[3]) if len(color) > 3 else 1.0,
        },
        "width": width if transform is None else width * scale,
        "pointCount": len(points),
        "points": points,
    }


def _run_paperkit_decode(
    bundle_path: Path,
    attachment_id: str,
    *,
    store_path: Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any] | None:
    path = paperkit_decode_path()
    if not path:
        return None
    payload = {
        "action": "decode_paper",
        "bundlePath": str(bundle_path),
        "attachmentId": attachment_id,
    }
    if store_path is not None:
        payload["storePath"] = str(store_path)
    try:
        proc = run_bundled_native(
            [str(path)],
            expected_target="bin/notesctl-paperkit-decode",
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 and not proc.stdout:
        return None
    try:
        return json.loads(proc.stdout.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _run_legacy_paper_helper(mode: str, bundle_path: Path, timeout: int) -> tuple[bytes, str]:
    path = legacy_helper_path()
    if not path:
        raise PaperError(
            f"{LEGACY_HELPER_NAME} helper is not installed. Compile it with:\n"
            "NATIVE_ARCH=$(uname -m)\n"
            'COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"\n'
            'clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O '
            "-framework Foundation -framework AppKit -framework PencilKit -framework PaperKit "
            "-sectcreate __TEXT __info_plist notesctl-pencilkit-Info.plist "
            "-o notesctl-paper notesctl-paper.m"
        )
    with tempfile.TemporaryDirectory() as tmp:
        out_path = Path(tmp) / "out"
        try:
            proc = run_bundled_native(
                [str(path), mode, str(bundle_path), str(out_path)],
                expected_target="bin/notesctl-paper",
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise PaperError(f"{LEGACY_HELPER_NAME} timed out after {timeout}s") from exc
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            raise PaperError(err or f"{LEGACY_HELPER_NAME} {mode} failed (exit {proc.returncode})")
        out = out_path.read_bytes() if out_path.exists() else b""
    return out, (proc.stdout or b"").decode("utf-8", "replace")


def try_vector_decode(
    bundle_path: Path,
    attachment_id: str | None = None,
    *,
    store_path: Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any] | None:
    """Recover vector paper elements (strokes + shapes) when the Swift helper is available."""
    if not bundle_path.is_dir():
        return None

    if attachment_id and _paperkit_decode_supported() and paperkit_decode_path():
        payload = _run_paperkit_decode(bundle_path, attachment_id, store_path=store_path, timeout=timeout)
        if payload and payload.get("status") == "ok":
            elements = payload.get("elements") or []
            strokes = [s for e in elements if (s := _element_to_legacy_stroke(e))]
            out: dict[str, Any] = {
                "vectorDecode": payload.get("vectorDecode") or "working",
                "decodePath": payload.get("decodePath"),
                "elementCount": payload.get("elementCount", len(elements)),
                "strokeCount": payload.get("strokeCount", len(strokes)),
                "shapeCount": payload.get("shapeCount", 0),
                "elements": elements,
                "strokes": strokes,
                "inks": payload.get("inks") or [],
                "bounds": payload.get("bounds"),
                "svg": payload.get("svg"),
                "pngBase64": payload.get("pngBase64"),
                "message": payload.get("message"),
            }
            shapes = [e for e in elements if e.get("type") == "shape"]
            if shapes:
                out["shapes"] = shapes
            if strokes or shapes:
                return out
            if payload.get("vectorDecode") in ("strokes-only", "strokes+partial-shapes", "strokes+shapes"):
                return out

    if legacy_helper_path():
        try:
            out, _ = _run_legacy_paper_helper("decode", bundle_path, timeout)
            payload = json.loads(out.decode("utf-8"))
        except (PaperError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        strokes = payload.get("strokes") or []
        payload["decodePath"] = LEGACY_DECODE_PATH
        payload["bestEffort"] = True
        if strokes:
            payload["vectorDecode"] = "strokes-only"
        else:
            payload["vectorDecode"] = payload.get("vectorDecode") or "raster-fallback"
        return payload
    return None


def raster_svg(image_path: Path, width: int, height: int) -> str:
    if (
        width <= 0
        or height <= 0
        or width > MAX_RASTER_AXIS
        or height > MAX_RASTER_AXIS
        or width * height > MAX_RASTER_PIXELS
    ):
        raise PaperError("fallback image dimensions exceed the raster limit")
    try:
        with image_path.open("rb") as handle:
            raw = handle.read(MAX_FALLBACK_IMAGE_BYTES + 1)
    except OSError as exc:
        raise PaperError(f"could not read fallback image: {exc}") from exc
    if len(raw) > MAX_FALLBACK_IMAGE_BYTES:
        raise PaperError(
            f"fallback image exceeds the {MAX_FALLBACK_IMAGE_BYTES}-byte limit"
        )
    data = base64.b64encode(raw).decode("ascii")
    mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<image width="{width}" height="{height}" href="data:{mime};base64,{data}"/>'
        "</svg>"
    )


def _account_identifier(store: NotesStore, account_pk: int | None) -> str | None:
    if account_pk is None:
        return None
    for account in store.accounts():
        if account["id"] == account_pk:
            return account.get("identifier")
    return None


def decode_paper_attachment(
    store: NotesStore,
    attachment: dict[str, Any],
    *,
    account_identifier: str | None = None,
) -> dict[str, Any]:
    """Decode one ``com.apple.paper`` attachment to JSON-friendly fields."""
    att_id = attachment.get("identifier")
    if not att_id:
        raise PaperError("paper attachment is missing an identifier")

    store_dir = store.path.parent
    acct_id = account_identifier or _account_identifier(store, attachment.get("accountId"))
    if not acct_id and attachment.get("noteId"):
        note_rows = store._rows(
            f"""
            SELECT {store._account_ref("note")} AS account_pk
            FROM ZICCLOUDSYNCINGOBJECT note
            WHERE note.Z_PK=?
            LIMIT 1
            """,
            (attachment["noteId"],),
        )
        if note_rows:
            acct_id = _account_identifier(store, note_rows[0]["account_pk"])

    bundle_path = paper_bundle_path(store_dir, acct_id, att_id) if acct_id else None
    fallback = resolve_fallback_image(store_dir, acct_id, att_id) if acct_id else None

    entry: dict[str, Any] = {
        "attachmentId": attachment.get("id"),
        "attachmentIdentifier": att_id,
        "uti": attachment.get("uti") or PAPER_UTI,
        "bundleId": att_id,
        "accountIdentifier": acct_id,
        "bundlePath": str(bundle_path) if bundle_path else None,
        "fallbackImagePath": str(fallback) if fallback else None,
        "strokeCount": 0,
        "shapeCount": 0,
        "elementCount": 0,
        "strokes": [],
        "elements": [],
        "shapes": [],
        "inks": [],
        "vectorDecode": "raster-fallback",
    }

    bundle_database = (
        confined_bundle_database_path(bundle_path)
        if bundle_path and bundle_path.is_dir()
        else None
    )
    if bundle_path and bundle_database is not None:
        entry["bundle"] = read_bundle_sqlite_meta(bundle_path)
        store_path = store.path if store.path.is_file() else resolve_store_path()
        vector = try_vector_decode(bundle_path, att_id, store_path=store_path)
        if vector:
            for key in (
                "strokeCount",
                "shapeCount",
                "elementCount",
                "strokes",
                "elements",
                "shapes",
                "inks",
                "vectorDecode",
                "decodePath",
                "bestEffort",
                "bounds",
                "svg",
                "pngBase64",
                "pdfBase64",
                "pdfVector",
                "message",
            ):
                if key in vector:
                    entry[key] = vector[key]
            if vector.get("strokes") or vector.get("shapes"):
                vd = vector.get("vectorDecode")
                if vd in ("strokes-only", "strokes+shapes", "strokes+partial-shapes"):
                    entry["vectorDecode"] = vd
                elif vector.get("shapeCount", 0) > 0:
                    entry["vectorDecode"] = "working"
                else:
                    entry["vectorDecode"] = vd or "working"

    if fallback and fallback.is_file():
        dims = png_dimensions(fallback)
        if dims:
            entry["size"] = {"width": dims[0], "height": dims[1]}
        else:
            entry["size"] = None
    else:
        entry["size"] = None

    if not entry.get("strokes") and not entry.get("elements") and not fallback:
        if bundle_database is not None:
            raise PaperError(
                f"could not decode the drawing in its paper bundle, and attachment {att_id} has no fallback image"
            )
        raise PaperError(f"no paper bundle or fallback image found for attachment {att_id}")

    return entry


def _attachments_in_body_order(note: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a ``get_note`` result's attachments in the order the body shows them.

    ``get_note`` lists attachments newest first, which stacked a note's
    drawings bottom to top. Attachments with no glyph follow in creation order.
    """
    positions: dict[str, int] = {}
    for block in note.get("blocks") or []:
        for run in block.get("runs") or []:
            identifier = str(run.get("attachmentIdentifier") or "").casefold()
            if identifier:
                positions.setdefault(identifier, len(positions))
    return sorted(
        note.get("attachments") or [],
        key=lambda item: (
            positions.get(str(item.get("identifier") or "").casefold(), len(positions)),
            int(item.get("id") or 0),
        ),
    )


def decode_note_papers(store: NotesStore, note_id: int | str) -> dict[str, Any]:
    note = store.get_note(note_id)
    account_identifier = _account_identifier(store, note.get("accountId"))
    drawings: list[dict[str, Any]] = []
    for attachment in _attachments_in_body_order(note):
        uti = (attachment.get("uti") or "").casefold()
        if uti != PAPER_UTI:
            continue
        att = dict(attachment)
        att["accountId"] = note.get("accountId")
        drawings.append(decode_paper_attachment(store, att, account_identifier=account_identifier))

    if not drawings:
        raise PaperError(f"no {PAPER_UTI} attachments in note {note_id}")

    return {
        "noteId": note["id"],
        "noteIdentifier": note.get("identifier"),
        "drawings": drawings,
    }


def paper_drawing_to_svg(drawing: dict[str, Any]) -> str:
    if drawing.get("svg"):
        return str(drawing["svg"])
    if drawing.get("strokes"):
        return drawing_to_svg(drawing)
    fallback = drawing.get("fallbackImagePath")
    size = drawing.get("size") or {}
    width = int(size.get("width") or 0)
    height = int(size.get("height") or 0)
    if fallback and width > 0 and height > 0:
        return raster_svg(Path(fallback), width, height)
    raise PaperError("drawing has no vector strokes and no sized fallback image")


def export_fallback_png(drawing: dict[str, Any], dest: str | Path) -> Path:
    fallback = drawing.get("fallbackImagePath")
    if not fallback:
        raise PaperError("no fallback image available for this paper drawing")
    from .output_capabilities import resolve_output_file

    output = resolve_output_file(str(dest))
    if output is not None:
        try:
            output.write_bytes(Path(fallback).read_bytes())
            return Path(output.display_path)
        finally:
            output.close()
    destination = Path(dest).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(fallback, destination)
    return destination


def export_decoded_png(drawing: dict[str, Any], dest: str | Path) -> Path:
    """Write vector-rendered PNG from paperkit decode when available."""
    b64 = drawing.get("pngBase64")
    if b64 is None or b64 == "":
        return export_fallback_png(drawing, dest)
    if not isinstance(b64, str):
        raise PaperError("decoded PNG payload must be base64 text")
    max_encoded_chars = 4 * ((MAX_FALLBACK_IMAGE_BYTES + 2) // 3)
    if len(b64) > max_encoded_chars:
        raise PaperError("decoded PNG exceeds byte limit")
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PaperError("decoded PNG payload is not valid base64") from exc
    if len(raw) > MAX_FALLBACK_IMAGE_BYTES:
        raise PaperError("decoded PNG exceeds byte limit")
    dimensions = _validated_png_dimensions(raw)
    if dimensions is None:
        raise PaperError("decoded PNG payload is not a PNG image")
    width, height = dimensions
    if (
        width < 1
        or height < 1
        or width > MAX_RASTER_AXIS
        or height > MAX_RASTER_AXIS
        or width * height > MAX_RASTER_PIXELS
    ):
        raise PaperError("decoded PNG dimensions exceed safety limit")
    from .output_capabilities import resolve_output_file

    output = resolve_output_file(str(dest))
    if output is not None:
        try:
            output.write_bytes(raw)
            return Path(output.display_path)
        finally:
            output.close()
    destination = Path(dest).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(raw)
    return destination


def _validated_png_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Validate PNG chunk boundaries and CRCs before exporting helper output."""
    if len(raw) < 45 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    offset = 8
    dimensions: tuple[int, int] | None = None
    saw_image_data = False
    while offset < len(raw):
        if offset + 12 > len(raw):
            return None
        length = struct.unpack(">I", raw[offset : offset + 4])[0]
        chunk_type = raw[offset + 4 : offset + 8]
        data_start = offset + 8
        data_end = data_start + length
        chunk_end = data_end + 4
        if chunk_end > len(raw):
            return None
        expected_crc = struct.unpack(">I", raw[data_end:chunk_end])[0]
        if zlib.crc32(chunk_type + raw[data_start:data_end]) & 0xFFFFFFFF != expected_crc:
            return None
        if dimensions is None:
            if chunk_type != b"IHDR" or length != 13:
                return None
            dimensions = struct.unpack(">II", raw[data_start : data_start + 8])
        elif chunk_type == b"IHDR":
            return None
        if chunk_type == b"IDAT":
            saw_image_data = True
        if chunk_type == b"IEND":
            return dimensions if length == 0 and saw_image_data and chunk_end == len(raw) else None
        offset = chunk_end
    return None
