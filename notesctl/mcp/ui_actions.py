"""Widget row and result actions, declared as data.

Each action is a host-proxied tools/call (or ui/open-link). ``{field}``
placeholders are filled from the acted-on row or preview result by the widget,
and ``{toolInput.name}`` from the arguments of the tool call the widget shows,
so Apply sends the request that was previewed. The widget offers an action only
when every ``requiredRowFields`` and ``requiredToolInputFields`` entry is present.
"""

from __future__ import annotations

from typing import Any

VIEW_NOTE: dict[str, Any] = {
    "id": "view_note",
    "title": "View Note",
    "kind": "rowButton",
    "toolName": "notesctl_show",
    "arguments": {"note_id": "{identifier}"},
    "requiredRowFields": ["identifier"],
    "toolCapability": "readOnly",
}

OPEN_IN_NOTES: dict[str, Any] = {
    "id": "open_in_notes",
    "title": "Open in Notes",
    "kind": "rowButton",
    "toolName": "ui/open-link",
    "arguments": {"url": "applenotes://showNote?identifier={identifier}"},
    "requiredRowFields": ["identifier"],
    "toolCapability": "readOnly",
}

CHECK_ITEM: dict[str, Any] = {
    "id": "check_item",
    "title": "Check",
    "kind": "checkOff",
    "toolName": "notesctl_check",
    # The item's text goes with its index, so a stale widget cannot check the item that moved into its place.
    "arguments": {
        "note_uuid": "{identifier}",
        "folder_identifier": "{folderIdentifier}",
        "index": "{index}",
        "expected_text": "{text}",
    },
    "requiredRowFields": ["identifier", "folderIdentifier", "index", "text"],
    "completedWhenField": "checked",
    "toolCapability": "write",
}

UNCHECK_ITEM: dict[str, Any] = {
    "id": "uncheck_item",
    "title": "Uncheck",
    "kind": "checkOff",
    "toolName": "notesctl_uncheck",
    # The item's text goes with its index, so a stale widget cannot check the item that moved into its place.
    "arguments": {
        "note_uuid": "{identifier}",
        "folder_identifier": "{folderIdentifier}",
        "index": "{index}",
        "expected_text": "{text}",
    },
    "requiredRowFields": ["identifier", "folderIdentifier", "index", "text"],
    "toolCapability": "write",
}

APPLY_EDIT: dict[str, Any] = {
    "id": "apply_edit",
    "title": "Apply",
    "kind": "rowButton",
    "placement": "result",
    "toolName": "notesctl_apply_edit",
    # The edit receipt only summarizes the operations and names no folder, so they come from the preview's arguments.
    "arguments": {
        "note_uuid": "{toolInput.note_uuid}",
        "folder_identifier": "{toolInput.folder_identifier}",
        "operations": "{toolInput.operations}",
        "revision_before": "{revisionBefore}",
    },
    "requiredRowFields": ["revisionBefore"],
    "requiredToolInputFields": ["note_uuid", "folder_identifier", "operations"],
    "toolCapability": "destructive",
}

APPLY_ADD_CONTENT: dict[str, Any] = {
    "id": "apply_add_content",
    "title": "Apply",
    "kind": "rowButton",
    "placement": "result",
    "toolName": "notesctl_add_content",
    # The compose receipt has no blocks, position, or folder, so they come from the preview's arguments.
    "arguments": {
        "note_uuid": "{toolInput.note_uuid}",
        "folder_identifier": "{toolInput.folder_identifier}",
        "blocks": "{toolInput.blocks}",
        "position": "{toolInput.position}",
        "revision_before": "{revisionBefore}",
    },
    "requiredRowFields": ["revisionBefore"],
    "requiredToolInputFields": ["note_uuid", "folder_identifier", "blocks", "position"],
    "toolCapability": "write",
}

APPLY_TRASH: dict[str, Any] = {
    "id": "apply_trash",
    "title": "Move to Recently Deleted",
    "kind": "rowButton",
    "placement": "result",
    "style": "destructive",
    "toolName": "notesctl_trash",
    "arguments": {
        "note_uuid": "{identifier}",
        "folder_identifier": "{folderIdentifier}",
        "revision_before": "{revisionBefore}",
    },
    "requiredRowFields": ["revisionBefore"],
    "toolCapability": "destructive",
}

_ACTIONS_BY_TOOL: dict[str, tuple[dict[str, Any], ...]] = {
    "notesctl_search": (VIEW_NOTE, OPEN_IN_NOTES),
    "notesctl_recent": (VIEW_NOTE, OPEN_IN_NOTES),
    "notesctl_show": (VIEW_NOTE, OPEN_IN_NOTES, CHECK_ITEM, UNCHECK_ITEM),
    "notesctl_preview_edit": (APPLY_EDIT,),
    "notesctl_preview_add_content": (APPLY_ADD_CONTENT,),
    "notesctl_preview_trash": (APPLY_TRASH,),
}


def actions_for_tool(tool_name: str) -> list[dict[str, Any]]:
    return [dict(action) for action in _ACTIONS_BY_TOOL.get(tool_name, ())]
