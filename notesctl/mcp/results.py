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
