"""The MCP Skills extension: one Agent Skill, ``notes``, for 2026-07-28 clients.

The skill's text ships as package data in ``mcp_assets/skills/notes/SKILL.md``,
so an installed wheel serves it. The Claude Code plugin carries a byte-identical
copy in ``plugins/claude-code/skills/notes/SKILL.md``. The server dispatches
``skills/list``, ``skills/get``, and ``resources/read`` of the skill's URI here,
and only for modern requests; legacy sessions never see the extension.
"""

from __future__ import annotations

import functools
import hashlib
import re
from pathlib import Path
from typing import Any

from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .protocol import LIST_TTL_MS

SKILL_URI_PREFIX = "skill://"
NOTES_SKILL_URI = "skill://notes/SKILL.md"
NOTES_SKILL_PATH = Path(__file__).resolve().parents[1] / "mcp_assets" / "skills" / "notes" / "SKILL.md"


def list_skills() -> dict[str, Any]:
    return {"skills": [_notes_skill()[1]]}


def get_skill(uri: Any) -> dict[str, Any]:
    if not isinstance(uri, str) or not uri:
        raise JsonRpcError(INVALID_PARAMS, "skills/get requires uri")
    if uri != NOTES_SKILL_URI:
        raise JsonRpcError(INVALID_PARAMS, f"No skill is served at {uri}", data={"uri": uri})
    return {"skill": _notes_skill()[1]}


def read_skill_file(uri: str) -> dict[str, Any]:
    """The ``resources/read`` result for a skill file. The skill is static, so any client may cache it."""

    if uri != NOTES_SKILL_URI:
        raise JsonRpcError(INVALID_PARAMS, "Resource not found", data={"uri": uri})
    text = _notes_skill()[0]
    return {
        "contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}],
        "ttlMs": LIST_TTL_MS,
        "cacheScope": "public",
    }


@functools.cache
def _notes_skill() -> tuple[str, dict[str, Any]]:
    """The skill's text and its listing entry, read once so every answer describes the same bytes."""

    raw = NOTES_SKILL_PATH.read_bytes()
    text = raw.decode("utf-8")
    entry = {
        "uri": NOTES_SKILL_URI,
        "frontmatter": frontmatter(text),
        "resources": [{"uri": NOTES_SKILL_URI, "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}],
    }
    return text, entry


def frontmatter(text: str) -> dict[str, str]:
    """A SKILL.md's frontmatter as a dict. Only plain one-line ``key: value`` pairs are accepted."""

    head, closed, _ = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not closed:
        raise ValueError("SKILL.md must open with a --- frontmatter block")
    fields: dict[str, str] = {}
    for line in head.split("\n"):
        key, separator, value = line.partition(": ")
        if not separator or not re.fullmatch(r"[a-z][a-z0-9-]*", key) or not value.strip():
            raise ValueError(f"SKILL.md frontmatter line is not a plain key: value pair: {line!r}")
        fields[key] = value.strip()
    return fields
