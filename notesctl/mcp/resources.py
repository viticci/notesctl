"""MCP resources: the Apps widget plus JSON views of folders, diagnostics, and one note."""

from __future__ import annotations

import re
from typing import Any

from . import APPS_MIME_TYPE, UI_RESOURCE_PREFIX
from .apps_metadata import resource_content_meta, resource_descriptor, widget_html
from .jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, JsonRpcError
from .results import RESOURCE_BYTE_LIMIT, result_text

NOTE_URI_PREFIX = "notesctl://note/"
FOLDERS_URI = "notesctl://folders"
DOCTOR_URI = "notesctl://doctor"

RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": NOTE_URI_PREFIX + "{uuid}",
        "name": "note",
        "title": "Note",
        "description": "One Apple Note as a Markdown export, addressed by UUID.",
        "mimeType": "application/json",
    }
]

STATIC_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": FOLDERS_URI,
        "name": "folders",
        "title": "Folders",
        "description": "Physical and smart folder hierarchy with exact identifiers.",
        "mimeType": "application/json",
    },
    {
        "uri": DOCTOR_URI,
        "name": "doctor",
        "title": "Doctor",
        "description": "Full NotesCTL diagnostics, as in notesctl doctor --verbose --json.",
        "mimeType": "application/json",
    },
]


def list_resources(*, apps: bool, mode: str = "full") -> list[dict[str, Any]]:
    resources = list(STATIC_RESOURCES)
    if apps and mode != "off":
        resources.append(resource_descriptor(mode))
    return resources


def read_resource(uri: str, *, executor: Any, mode: str = "full") -> dict[str, Any]:
    # A conversation started before an update still asks for the old address.
    # The address names the layout, so a page cached under it matches its name.
    widget = re.fullmatch(re.escape(UI_RESOURCE_PREFIX) + r"(compact-)?[0-9a-z]+\.html", uri)
    if widget and mode != "off":
        layout = "compact" if widget.group(1) else "full"
        content = {"uri": uri, "mimeType": APPS_MIME_TYPE, "text": widget_html(layout), "_meta": resource_content_meta(layout)}
        return {"contents": [content]}
    if uri == FOLDERS_URI:
        argv, tool = ["folders", "--tree"], "notesctl_folders"
    elif uri == DOCTOR_URI:
        argv, tool = ["doctor", "--verbose"], "notesctl_doctor"
    elif uri.startswith(NOTE_URI_PREFIX) and len(uri) > len(NOTE_URI_PREFIX):
        argv, tool = ["export", "--note", uri[len(NOTE_URI_PREFIX):], "--export-format", "markdown"], "notesctl_show"
    else:
        raise JsonRpcError(INVALID_PARAMS, "Resource not found", data={"uri": uri})
    payload = executor.run(argv, tool=tool, limit=RESOURCE_BYTE_LIMIT)
    _raise_for_failure(uri, payload)
    if payload.get("truncated") and payload.get("stdout"):
        raise JsonRpcError(INTERNAL_ERROR, f"Resource is larger than {RESOURCE_BYTE_LIMIT} bytes", data={"uri": uri})
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": result_text(payload)}]}


def _raise_for_failure(uri: str, payload: dict[str, Any]) -> None:
    """A command that failed is a JSON-RPC error, not the resource's contents."""

    if payload.get("succeeded"):
        return
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    if uri == DOCTOR_URI and result and "code" not in result:
        return  # doctor exits 1 when something needs attention, and its report is what this resource is for
    message = str(result.get("message") or "").strip()
    if uri.startswith(NOTE_URI_PREFIX) and (message.startswith("No active note found:") or result.get("code") == "usage_error"):
        raise JsonRpcError(INVALID_PARAMS, "Resource not found", data={"uri": uri})
    stderr = str(payload.get("stderr") or "").strip().splitlines()
    detail = message or (stderr[-1] if stderr else f"notesctl exited with status {payload.get('exitCode')}")
    data: dict[str, Any] = {"uri": uri, "exitCode": payload.get("exitCode")}
    if result.get("code"):
        data["code"] = result["code"]
    raise JsonRpcError(INTERNAL_ERROR, detail, data=data)
