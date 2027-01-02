"""Tool result envelopes, plus the shaping that keeps notesctl_show widget-ready."""

from __future__ import annotations

import json
from typing import Any, Callable

from .jsonrpc import JsonRpcError, parse_line

# Caps on what one tool result carries back. JSON results above the limit are
# returned as clipped text with truncated=true instead of a broken document.
RESULT_BYTE_LIMIT = 48_000
# Batch reports must arrive whole: preview items feed apply, and apply rows say
# which notes changed, failed, or were never attempted. At the 100-note cap
# they run about 50-54 KB, and their size cannot grow past that cap. A two-hour
# recording's transcript runs about 100 KB.
LONG_RESULT_BYTE_LIMIT = 128_000
# Resources and completion candidates are read on request and never become a
# tool result in the model's context, so a clipped folder tree or note would
# only be broken JSON. They are bounded like the largest request the server takes.
RESOURCE_BYTE_LIMIT = 4 * 1024 * 1024
STDERR_BYTE_LIMIT = 16_000
# What _parse_json returns for output that is not JSON; a JSON null is None.
NOT_JSON = object()


def envelope(
    *,
    tool: str,
    exit_code: int,
    stdout: str,
    stderr: str,
    duration_seconds: float,
    shape: Callable[[Any], Any] | None = None,
    limit: int = RESULT_BYTE_LIMIT,
) -> dict[str, Any]:
    """The structuredContent every tool returns.

    ``result`` is the CLI's parsed JSON, passed through ``shape`` when the
    command succeeded. ``stdout`` keeps text only when the output was not JSON
    or was larger than ``limit`` bytes, so a note is never sent twice. Shaping
    runs before the size limit: stripping paths can make a note fit, and
    clipped JSON is the shaped result, so it never carries what shaping removed.
    """

    result: Any = {}
    text = ""
    truncated = False
    parsed = _parse_json(stdout)
    if parsed is not NOT_JSON and parsed is not None and shape is not None and exit_code == 0:
        parsed = shape(parsed)
    if parsed is NOT_JSON:
        text, truncated = _clip(stdout, limit)
    else:
        encoded = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= limit:
            result = parsed
        else:
            text, truncated = _clip(encoded, limit)
    stderr, stderr_truncated = _clip(stderr, STDERR_BYTE_LIMIT)
    return {
        "tool": tool,
        "exitCode": int(exit_code),
        "succeeded": exit_code == 0,
        "result": result,
        "stdout": text,
        "stderr": stderr,
        "durationSeconds": round(duration_seconds, 6),
        "truncated": truncated or stderr_truncated,
    }


def _parse_json(text: str) -> Any:
    """The parsed JSON value, or NOT_JSON for empty or non-JSON output."""
    text = text.strip()
    if not text:
        return NOT_JSON
    try:
        value = parse_line(text)
        # A CLI error containing an invalid filesystem character is text,
        # never an exception raised while constructing its tool result.
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except (JsonRpcError, ValueError, RecursionError, UnicodeError):
        return NOT_JSON


def _clip(text: str, limit: int) -> tuple[str, bool]:
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", "ignore"), True


def result_text(payload: dict[str, Any]) -> str:
    """The tool output as one JSON document, for resources and text fallbacks."""

    if payload["stdout"]:
        return payload["stdout"]
    return json.dumps(payload["result"], ensure_ascii=False, separators=(",", ":"))


def with_ui_hints(payload: dict[str, Any], *, profile: str, meta: dict[str, Any]) -> dict[str, Any]:
    """Copy the profile and widget linkage onto structuredContent for hosts that strip `_meta`."""

    if not meta:
        return payload
    structured = dict(payload)
    structured["profile"] = profile
    if isinstance(meta.get("ui"), dict):
        structured["ui"] = meta["ui"]
    return structured


def text_content(structured: dict[str, Any]) -> str:
    return json.dumps(structured, ensure_ascii=False, separators=(",", ":"))


# ── notesctl_show shaping ────────────────────────────────────────────────────

_PATH_KEYS = frozenset({"path", "paths", "assetPaths", "previewPath"})


def shape_show_result(result: Any) -> Any:
    """Strip local attachment paths and stamp checklist items so the widget can check them off.

    Each checklist item gets its 0-based ``index`` (the value notesctl_check
    takes) plus the note's ``identifier`` and ``folderIdentifier``. The native
    check helper numbers every checklist paragraph, empty ones included, so an
    empty item still takes its number; it gets no stamp, so it offers no Check.
    """

    if not isinstance(result, dict) or result.get("status") == "error":
        return result
    shaped = _strip_path_keys(result)
    identifier = shaped.get("identifier")
    folder_identifier = shaped.get("folderIdentifier") or shaped.get("folder_identifier")
    stamp = {}
    if isinstance(identifier, str):
        stamp["identifier"] = identifier
    if isinstance(folder_identifier, str):
        stamp["folderIdentifier"] = folder_identifier
        stamp["folder_identifier"] = folder_identifier
    blocks = shaped.get("blocks")
    if isinstance(blocks, list):
        index = 0
        stamped = []
        for block in blocks:
            if isinstance(block, dict) and block.get("style") == "checklist" or (
                isinstance(block, dict) and block.get("type") == "checklist"
            ):
                block = dict(block)
                items = block.get("items")
                if isinstance(items, list):
                    rows = []
                    for entry in items:
                        row = {"text": entry, "checked": False} if isinstance(entry, str) else dict(entry) if isinstance(entry, dict) else None
                        if row is None:
                            rows.append(entry)
                            continue
                        row["checked"] = row.get("checked") is True
                        if row.get("text") != "":
                            row["index"] = index
                            row.update(stamp)
                        index += 1
                        rows.append(row)
                    block["items"] = rows
                else:
                    if block.get("text") != "":
                        block["index"] = index
                        block.update(stamp)
                    index += 1
            stamped.append(block)
        shaped["blocks"] = stamped
    return shaped


def strip_local_paths(value: Any) -> Any:
    """Drop attachment file paths: they name files inside the Notes store on this Mac."""

    return _strip_path_keys(value)


def _strip_path_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _strip_path_keys(item) for key, item in value.items() if key not in _PATH_KEYS}
    if isinstance(value, list):
        return [_strip_path_keys(item) for item in value]
    return value


# ── Notes too large for one result ───────────────────────────────────────────

# Copies of the text and lists derived from it, in the order they go when a
# note is over the limit. The first two repeat `markdown`; `blocks` goes next.
_DROPPABLE_FIELDS = ("decodedStrings", "body", "blocks", "tokenRuns", "links", "attachments", "firstImage")
# What a Markdown-only read keeps beside the text.
_MARKDOWN_FIELDS = (
    "id", "identifier", "title", "folder", "folderIdentifier", "account", "created", "modified",
    "modifiedCheckpoint", "deepLink", "isShared", "isLocked", "textDecoded", "attachmentCount",
    "charCount", "wordCount", "tags",
)
_KEPT_FIELDS = frozenset({"id", "identifier", "title", "folderIdentifier", "markdown"})
_READ_IN_PAGES = 'Read the whole note in pages with notesctl_show: pass format "markdown", then each page.nextOffset as offset.'


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _page_end(text: str, start: int, room: int) -> int:
    """Where a page from ``start`` ends so that its JSON string takes at most ``room`` bytes."""

    low, high = start, min(len(text), start + max(room, 0))
    while low < high:
        middle = (low + high + 1) // 2
        if _size(text[start:middle]) <= room:
            low = middle
        else:
            high = middle - 1
    if low == len(text):
        return low
    # End on a line break when one is near, so pages rarely split a paragraph.
    newline = text.rfind("\n", start + (low - start) // 2, low)
    return newline + 1 if newline >= 0 else max(low, start + 1)


def _paged(result: dict[str, Any], key: str, text: str, offset: int, limit: int) -> dict[str, Any]:
    offset = min(offset, len(text))
    page = {"offset": offset, "nextOffset": len(text), "totalLength": len(text)}
    end = _page_end(text, offset, limit - _size({**result, key: "", "page": page}))
    page["nextOffset"] = end if end < len(text) else None
    return {**result, key: text[offset:end], "page": page}


def fit_note(
    note: Any, *, markdown_only: bool = False, offset: int | None = None,
    limit: int = RESULT_BYTE_LIMIT, hint: str | None = None,
) -> Any:
    """One note as valid JSON within ``limit`` bytes.

    A note that fits comes back unchanged. A larger one loses its redundant and
    derived fields, named in ``omittedFields``. When the text alone is too
    large, or the caller asks for an ``offset``, ``markdown`` holds one page and
    ``page`` says where the next one starts.
    """

    if not isinstance(note, dict) or note.get("status") == "error":
        return note
    asked = markdown_only or offset is not None
    if not asked and _size(note) <= limit:
        return note
    text = str(note.get("markdown") or note.get("body") or "")
    kept = {key: note[key] for key in _MARKDOWN_FIELDS if key in note} if asked else dict(note)
    kept["markdown"] = text
    omitted: list[str] = []

    def drop(key: str) -> None:
        kept.pop(key)
        if not asked:
            omitted.append(key)
            kept["omittedFields"] = omitted

    def fits() -> bool:
        return _size(kept) <= limit

    if not asked:
        for key in _DROPPABLE_FIELDS:
            if fits():
                return kept
            if kept.get(key):
                drop(key)
    if offset is None and fits():
        return kept
    # Whatever else is large goes before the text is cut, largest first.
    others = sorted((key for key in kept if key not in _KEPT_FIELDS and key != "omittedFields"),
                    key=lambda key: -_size(kept[key]))
    for key in others:
        if _size(kept[key]) < 1_000:
            break
        drop(key)
        if offset is None and fits():
            return kept
    if isinstance(kept.get("title"), str) and len(kept["title"]) > 1_000:
        kept["title"] = kept["title"][:1_000]
    if hint:
        kept["hint"] = hint
    return _paged(kept, "markdown", text, offset or 0, limit)


def fit_run_note(note: Any) -> Any:
    """``notesctl_run show``: the same fitting, with a pointer to the tool that reads the next page."""

    return fit_note(note, hint=_READ_IN_PAGES)


def fit_export(export: Any, *, one_note: bool) -> Any:
    """``notesctl_run export`` of one note: valid JSON when the export is over the limit."""

    if not one_note or not isinstance(export, dict) or _size(export) <= RESULT_BYTE_LIMIT:
        return export
    notes = export.get("notes")
    if isinstance(notes, list) and len(notes) == 1:
        room = RESULT_BYTE_LIMIT - _size({**export, "notes": []})
        return {**export, "notes": [fit_note(notes[0], limit=room, hint=_READ_IN_PAGES)]}
    key = export.get("format")
    if key in ("markdown", "html") and isinstance(export.get(key), str):
        rest = {name: value for name, value in export.items() if name != key}
        if _size(rest) > RESULT_BYTE_LIMIT // 4:
            rest = {name: rest[name] for name in ("status", "format", "count") if name in rest}
        rest = {**rest, "clipped": True, "hint": _READ_IN_PAGES}
        end = _page_end(export[key], 0, RESULT_BYTE_LIMIT - _size({**rest, key: ""}))
        return {**rest, key: export[key][:end]}
    return export
