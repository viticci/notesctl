"""MCP prompts for recent-note triage, summarization, and composition."""

from __future__ import annotations

from typing import Any

from .jsonrpc import INVALID_PARAMS, JsonRpcError

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "triage-recent",
        "title": "Triage recent notes",
        "description": "Review recently modified notes and propose a short triage plan.",
        "arguments": [
            {
                "name": "folder",
                "description": "Optional folder display name or exact identifier.",
                "required": False,
            },
            {
                "name": "limit",
                "description": "How many recent notes to consider (default 10).",
                "required": False,
            },
        ],
    },
    {
        "name": "summarize-note",
        "title": "Summarize a note",
        "description": "Summarize one Apple Note identified by numeric id or UUID.",
        "arguments": [
            {
                "name": "note_id",
                "description": "Numeric NotesCTL id or Apple Notes UUID.",
                "required": True,
            },
        ],
    },
    {
        "name": "compose-note",
        "title": "Compose a note",
        "description": "Draft structured NotesCTL blocks for a new note from a brief.",
        "arguments": [
            {
                "name": "title",
                "description": "Working title for the new note.",
                "required": True,
            },
            {
                "name": "folder",
                "description": "Destination folder display name or exact identifier.",
                "required": False,
            },
            {
                "name": "account",
                "description": "Destination account display name or exact identifier.",
                "required": False,
            },
            {
                "name": "brief",
                "description": "What the note should capture.",
                "required": True,
            },
        ],
    },
]

_BY_NAME = {item["name"]: item for item in PROMPTS}


def get_prompt(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    spec = _BY_NAME.get(name)
    if spec is None:
        raise JsonRpcError(INVALID_PARAMS, f"Unknown prompt: {name}")
    arguments = arguments or {}
    for argument in spec.get("arguments") or []:
        if argument.get("required") and arguments.get(argument["name"]) in (None, ""):
            raise JsonRpcError(INVALID_PARAMS, f"Missing prompt argument: {argument['name']}")
    messages = _messages_for(name, arguments)
    return {
        "description": spec["description"],
        "messages": messages,
    }


def _messages_for(name: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    if name == "triage-recent":
        folder = arguments.get("folder") or "any folder"
        limit = arguments.get("limit") or "10"
        text = (
            f"Triage the {limit} most recently modified Apple Notes in {folder}. "
            "Use notesctl_recent then notesctl_show only for notes that need a closer look. "
            "Group them into act now, later, and ignore, citing identifiers."
        )
    elif name == "summarize-note":
        text = (
            f"Summarize Apple Note {arguments.get('note_id')} using notesctl_show. "
            "If the result has page.nextOffset, read every page by passing it as offset. "
            "Return title, folder, key points, open checklists, and follow-ups. "
            "Do not expose raw attachment paths."
        )
    else:
        title = arguments.get("title")
        brief = arguments.get("brief")
        folder = arguments.get("folder")
        account = arguments.get("account")
        location = []
        if folder:
            location.append(f"folder {folder}")
        if account:
            location.append(f"account {account}")
        where = f" in {' and '.join(location)}" if location else ""
        text = (
            f"Compose a new Apple Note titled {title!r}{where} from this brief:\n\n{brief}\n\n"
            "Use notesctl_folders / notesctl_accounts when exact placement matters, then "
            "notesctl_create with path-free blocks. Do not attach files."
        )
    return [
        {
            "role": "user",
            "content": {"type": "text", "text": text},
        }
    ]
