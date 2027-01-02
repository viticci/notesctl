"""The frozen NotesCTL MCP tool surface, plus helpers shared by the harness tests."""

from __future__ import annotations

import sys
from typing import Any

MCP_TOOL_NAMES = (
    "notesctl_doctor",
    "notesctl_capabilities",
    "notesctl_accounts",
    "notesctl_folders",
    "notesctl_tags",
    "notesctl_search",
    "notesctl_recent",
    "notesctl_show",
    "notesctl_attachments",
    "notesctl_links",
    "notesctl_table",
    "notesctl_transcribe",
    "notesctl_transcribe_audio",
    "notesctl_open_link",
    "notesctl_sync_status",
    "notesctl_create",
    "notesctl_preview_add_content",
    "notesctl_add_content",
    "notesctl_attach_file",
    "notesctl_create_with_attachment",
    "notesctl_import_markdown",
    "notesctl_move",
    "notesctl_mkfolder",
    "notesctl_preview_edit",
    "notesctl_apply_edit",
    "notesctl_add_tags",
    "notesctl_remove_tags",
    "notesctl_checklist_add",
    "notesctl_check",
    "notesctl_uncheck",
    "notesctl_pin",
    "notesctl_unpin",
    "notesctl_preview_trash",
    "notesctl_trash",
    "notesctl_preview_batch",
    "notesctl_apply_batch",
    "notesctl_run",
)

# Tools the conformance matrix calls for real against the synthetic store. Preview
# tools need a live note UUID and writes must never reach Notes.app, so they are
# called with no arguments and rejected before any CLI runs.
CHEAP_READ_TOOLS = frozenset(
    {
        "notesctl_doctor",
        "notesctl_capabilities",
        "notesctl_accounts",
        "notesctl_folders",
        "notesctl_tags",
        "notesctl_search",
        "notesctl_recent",
        "notesctl_show",
        "notesctl_attachments",
        "notesctl_links",
        "notesctl_table",
        "notesctl_transcribe",
        "notesctl_open_link",
        "notesctl_sync_status",
        "notesctl_run",
    }
)


def mcp_serve_argv() -> list[str]:
    return [sys.executable, "-u", "-m", "notesctl", "mcp", "serve"]


def arguments_for_tool(name: str, schema: dict | None, note_refs: dict[str, str]) -> dict:
    """Arguments that exercise a tool against the synthetic store without touching Notes.app.

    Cheap read tools get real fixture values. Everything else gets no arguments,
    so the server rejects the call in-process before any CLI runs.
    """

    if name not in CHEAP_READ_TOOLS:
        return {}
    properties = (schema or {}).get("properties") or {}
    values = {
        "query": "Welcome",
        "limit": 5,
        "scan_limit": 50,
        "note_id": note_refs["id"],
        "folder": "Notes",
        "args": ["folders"],
        "stdin": "",
    }
    filled = {}
    for key, spec in properties.items():
        if key in values:
            value = values[key]
            if spec.get("type") == "integer" and isinstance(value, str):
                value = int(value)
            filled[key] = value
    if name == "notesctl_links":
        del filled["folder"]  # one note or one folder, not both
    if name == "notesctl_transcribe":
        filled["note_id"] = "note-missing-transcribe"
    return filled


def checklist_rows(note: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows the widget builds from a shaped notesctl_show result for Check/Uncheck."""

    rows: list[dict[str, Any]] = []
    for block in note.get("blocks") or []:
        if not isinstance(block, dict) or block.get("style") != "checklist" and block.get("type") != "checklist":
            continue
        items = block.get("items") if isinstance(block.get("items"), list) else [block]
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                rows.append(item)
    return rows
