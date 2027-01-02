"""NotesCTL's local MCP server: a stdio JSON-RPC front end for the notesctl CLI."""

from __future__ import annotations

import hashlib
from pathlib import Path

SERVER_NAME = "notesctl"
SERVER_TITLE = "NotesCTL Apple Notes"
SERVER_WEBSITE = "https://github.com/viticci/notesctl"
# AI apps cache a widget by its address, so the address carries a digest of
# the widget: an update that changes the widget gets a new one. Any earlier
# address still resolves to the current widget (see resources.read_resource).
# The compact layout has an address of its own (apps_metadata.widget_uri).
UI_RESOURCE_PREFIX = "ui://notesctl/widget-"
UI_RESOURCE_URI = (
    UI_RESOURCE_PREFIX
    + hashlib.sha256((Path(__file__).resolve().parents[1] / "mcp_assets" / "notesctl-widget.html").read_bytes()).hexdigest()[:12]
    + ".html"
)
UI_META_KEY = "net.macstories.notesctl/ui"
APPS_EXTENSION = "io.modelcontextprotocol/ui"
SKILLS_EXTENSION = "io.modelcontextprotocol/skills"  # 2026-07-28 only; see skills.py
TASKS_EXTENSION = "io.modelcontextprotocol/tasks"  # 2026-07-28 only; see tasks.py
FILES_EXTENSION = "io.modelcontextprotocol/files"  # 2026-07-28 only, experimental draft; see uploads.py
APPS_MIME_TYPE = "text/html;profile=mcp-app"
HTTP_DEFAULT_PORT = 7363  # loopback port of the Tailscale endpoint; RemCTL uses 7362
