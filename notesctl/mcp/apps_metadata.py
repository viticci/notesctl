"""MCP Apps (io.modelcontextprotocol/ui) metadata for the NotesCTL widget.

Every piece of widget linkage the server emits comes from here so tools/list,
resources/list, resources/read, and tool results stay consistent. Protocol
negotiation lives in protocol.py and server.py.
"""

from __future__ import annotations

import hashlib
from functools import cache
from pathlib import Path
from typing import Any

from .. import preferences
from . import APPS_EXTENSION, APPS_MIME_TYPE, UI_META_KEY, UI_RESOURCE_PREFIX, UI_RESOURCE_URI

WIDGET_PATH = Path(__file__).resolve().parents[1] / "mcp_assets" / "notesctl-widget.html"
WIDGET_DESCRIPTION = (
    "Renders NotesCTL results as note tables with View and Open in Notes actions, "
    "note documents with checklist check-off, preview-then-apply confirmations, and diagnostics."
)
COMPACT_WIDGET_DESCRIPTION = (
    "Sums up each NotesCTL result on one line, and keeps the full view with its Apply button for previews."
)
COMPACT_URI_PREFIX = UI_RESOURCE_PREFIX + "compact-"
NOTE_ACCENT = "light-dark(#7a5900, #ffd60a)"

# Sandbox policy for the widget: no fetch/XHR origins, no external resources,
# clipboard write for the Copy result button.
UI_POLICY: dict[str, Any] = {
    "prefersBorder": True,
    "csp": {"connectDomains": [], "resourceDomains": []},
    "permissions": {"clipboardWrite": {}},
}

# How the widget lays out note rows, documents, transcripts, and change results.
NOTE_TABLE: dict[str, Any] = {
    "columns": [
        {"key": "title", "title": "Note", "primary": True, "subtitleKey": "bodyPreview"},
        {"key": "modified", "title": "Modified", "derive": "datetime", "sourceKey": "modified"},
        {"key": "folder", "title": "Folder"},
        # Most libraries have one account; the column appears when rows differ.
        {"key": "account", "title": "Account", "hideWhenUniform": True},
        {"key": "attachments", "title": "Attachments", "derive": "quantity", "sourceKey": "attachmentCount"},
        {
            "key": "pinned",
            "title": "Pinned",
            "derive": "booleanLabel",
            "sourceKey": ["pinned", "isPinned"],
            "trueLabel": "Pinned",
        },
        {
            "key": "locked",
            "title": "Locked",
            "derive": "booleanLabel",
            "sourceKey": ["isLocked", "locked"],
            "trueLabel": "Locked",
        },
    ],
    "hiddenColumns": [
        "id",
        "identifier",
        "titleSource",
        "folderId",
        "folderIdentifier",
        "accountId",
        "created",
        "modifiedCheckpoint",
        "changeCursor",
        "pinned",
        "isPinned",
        "isLocked",
        "locked",
        "hasChecklist",
        "hasEmphasis",
        "isSystemPaper",
        "attachmentCount",
        "bodyPreview",
        "textDecoded",
        "wordCount",
        "body",
        "decodedStrings",
        "deepLink",
        "url",
    ],
    "document": {
        "bodyKey": ["markdown", "transcript"],
        "titleKey": "title",
        "titleFromFirstHeading": True,
        "fallbackTitle": "Note",
    },
    "groups": [
        {
            "key": "transcripts",
            "title": "Transcripts",
            "style": "documentList",
            "bodyKey": ["transcript", "message"],
            "statusKey": "status",
            "statusTitles": {"ok": "Available", "error": "Error"},
            "pendingKey": "needsTranscription",
            "pendingTitle": "Pending",
            "fallbackRowTitle": "Recording",
        }
    ],
    "context": [
        {"path": "blocksApplied", "title": "Blocks Added"},
        {"path": "blocksPlanned", "title": "Blocks Planned"},
        {"path": "operationCount", "title": "Operations"},
        {"path": "wouldChange", "title": "Would Change"},
        {"path": "pushState", "title": "Sync"},
        {"path": "syncDurability", "title": "Durability"},
    ],
    "change": {
        "actionKey": "status",
        "dryRunKey": "dryRun",
        "warningsKey": "warnings",
        "previewActions": ["planned"],
        "titles": {
            "planned": "Preview ready",
            "created": "Note created",
            "updated": "Note updated",
            "deleted": "Moved to Recently Deleted",
            "ok": "No changes",
        },
    },
}


def widget_mode() -> str:
    """The mcp.widget preference: "full", "compact", or "off".

    Read on every request, so the long-running HTTP endpoint follows a change too.
    """

    mode = preferences.get(preferences.MCP_WIDGET)
    return mode if mode in ("compact", "off") else "full"


@cache
def widget_html(mode: str = "full") -> str:
    """The widget page. The compact one is the same file, marked on its root element.

    The layout travels inside the page because some apps, Claude Desktop among
    them, don't pass a result's hints on to the widget.
    """

    html = WIDGET_PATH.read_text(encoding="utf-8")
    if mode == "compact":
        return html.replace('<html lang="en">', '<html lang="en" data-mrw-layout="compact">', 1)
    return html


@cache
def widget_sha256(mode: str = "full") -> str:
    if mode == "compact":
        return hashlib.sha256(widget_html(mode).encode("utf-8")).hexdigest()
    return hashlib.sha256(WIDGET_PATH.read_bytes()).hexdigest()


def widget_uri(mode: str = "full") -> str:
    """Each layout has its own address, so an app never shows the cached page of the other."""

    return COMPACT_URI_PREFIX + widget_sha256(mode)[:12] + ".html" if mode == "compact" else UI_RESOURCE_URI


def _description(mode: str) -> str:
    return COMPACT_WIDGET_DESCRIPTION if mode == "compact" else WIDGET_DESCRIPTION


# ── Media-type negotiation ───────────────────────────────────────────────────


def normalized_media_type(raw: str) -> str:
    """Canonical media type: lowercase essence, unquoted and sorted parameters.

    RFC 9110 lets a host spell ``text/html; profile="mcp-app"`` or add
    ``;charset=utf-8``; a byte-exact comparison would refuse the widget to a
    client that supports it.
    """

    pieces = raw.split(";")
    essence = pieces[0].strip().lower()
    parameters: list[str] = []
    for piece in pieces[1:]:
        parameter = piece.strip()
        if not parameter:
            continue
        if "=" not in parameter:
            parameters.append(parameter.lower())
            continue
        name, value = parameter.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        parameters.append(f"{name.strip().lower()}={value}")
    return essence + "".join(f";{item}" for item in sorted(parameters))


def is_html_app_media_type(raw: str) -> bool:
    expected = normalized_media_type(APPS_MIME_TYPE).split(";")
    actual = normalized_media_type(raw).split(";")
    return actual[0] == expected[0] and set(expected[1:]) <= set(actual[1:])


def client_supports_html_app(capabilities: Any) -> bool:
    if not isinstance(capabilities, dict):
        return False
    extensions = capabilities.get("extensions")
    if not isinstance(extensions, dict):
        return False
    ui = extensions.get(APPS_EXTENSION)
    if not isinstance(ui, dict):
        return False
    mime_types = ui.get("mimeTypes")
    if not isinstance(mime_types, list):
        return False
    return any(isinstance(item, str) and is_html_app_media_type(item) for item in mime_types)


# ── Linkage and hints ────────────────────────────────────────────────────────


def tool_ui_meta(*, apps: bool, legacy_aliases: bool, mode: str = "full") -> dict[str, Any]:
    """Tool-descriptor `_meta` that links the widget.

    Clients that negotiated MCP Apps get the standard nested `ui` block plus
    the compatibility aliases. Legacy clients that did not negotiate still get
    the deprecated flat key and ChatGPT's aliases, because those hosts predate
    capability negotiation. Modern clients without Apps get nothing, and so
    does every client when ``mode`` is "off".
    """

    meta: dict[str, Any] = {}
    if mode == "off":
        return meta
    uri = widget_uri(mode)
    if apps:
        meta["ui"] = {"resourceUri": uri, "visibility": ["model", "app"]}
    if apps or legacy_aliases:
        meta["ui/resourceUri"] = uri
        meta["openai/outputTemplate"] = uri
        meta["openai/widgetAccessible"] = True
    return meta


def result_ui_meta(tool: Any, *, apps: bool, legacy_aliases: bool, mode: str = "full") -> dict[str, Any]:
    """CallToolResult `_meta`: the linkage plus the rendering hints the widget reads."""

    meta = tool_ui_meta(apps=apps, legacy_aliases=legacy_aliases, mode=mode)
    if not meta:
        return {}
    meta[UI_META_KEY] = {
        "version": 1,
        "profile": tool.profile,
        "toolTitle": tool.title,
        "toolName": tool.name,
        "capability": tool.capability,
        "category": "Notes",
        "accent": NOTE_ACCENT,
        "table": NOTE_TABLE,
        "groups": NOTE_TABLE["groups"],
        "change": NOTE_TABLE["change"],
        "actions": tool.actions,
    }
    return meta


def resource_descriptor(mode: str = "full") -> dict[str, Any]:
    """The widget's resources/list entry. Hosts may apply the sandbox policy from here."""

    return {
        "uri": widget_uri(mode),
        "name": "notesctl-widget",
        "title": "NotesCTL Tool Output",
        "description": _description(mode),
        "mimeType": APPS_MIME_TYPE,
        "_meta": {"ui": UI_POLICY, "notesctl/widgetSha256": widget_sha256(mode)},
    }


def resource_content_meta(mode: str = "full") -> dict[str, Any]:
    return {
        "ui": UI_POLICY,
        "openai/widgetDescription": _description(mode),
        "openai/widgetPrefersBorder": True,
        "openai/widgetCSP": {"connect_domains": [], "resource_domains": []},
    }
