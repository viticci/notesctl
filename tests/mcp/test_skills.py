"""The Skills extension: the notes skill for 2026-07-28 clients, and nothing for legacy sessions."""

from __future__ import annotations

import hashlib
import re
from importlib.resources import files
from pathlib import Path

import pytest

from notesctl.mcp import SKILLS_EXTENSION
from notesctl.mcp.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND
from notesctl.mcp.protocol import CLIENT_CAPABILITIES_META, LIST_TTL_MS, MODERN_VERSION, PROTOCOL_VERSION_META
from notesctl.mcp.server import Dispatcher
from notesctl.mcp.skills import NOTES_SKILL_URI, frontmatter
from tests.mcp.contract import MCP_TOOL_NAMES

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SKILL = ROOT / "plugins" / "claude-code" / "skills" / "notes" / "SKILL.md"
MISSING = "skill://nope/SKILL.md"


def modern(dispatcher: Dispatcher, method: str, **params) -> dict:
    meta = {PROTOCOL_VERSION_META: MODERN_VERSION, CLIENT_CAPABILITIES_META: {}}
    return dispatcher.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}})


def legacy(dispatcher: Dispatcher, method: str, **params) -> dict:
    return dispatcher.handle({"jsonrpc": "2.0", "id": 2, "method": method, "params": params})


@pytest.mark.parametrize("plugin", [False, True])
def test_a_modern_client_discovers_lists_gets_and_reads_the_notes_skill(plugin: bool, monkeypatch) -> None:
    if plugin:
        monkeypatch.setenv("NOTESCTL_PLUGIN", "1")
    else:
        monkeypatch.delenv("NOTESCTL_PLUGIN", raising=False)
    dispatcher = Dispatcher()
    capabilities = modern(dispatcher, "server/discover")["result"]["capabilities"]
    assert capabilities["extensions"][SKILLS_EXTENSION] == {} and "resources" in capabilities

    listed = modern(dispatcher, "skills/list")["result"]
    assert (listed["resultType"], listed["ttlMs"], listed["cacheScope"]) == ("complete", LIST_TTL_MS, "public")
    assert "nextCursor" not in listed
    [entry] = listed["skills"]
    assert modern(dispatcher, "skills/get", uri=NOTES_SKILL_URI)["result"]["skill"] == entry

    read = modern(dispatcher, "resources/read", uri=NOTES_SKILL_URI)["result"]
    assert (read["ttlMs"], read["cacheScope"]) == (LIST_TTL_MS, "public")
    [content] = read["contents"]
    raw = content["text"].encode("utf-8")
    assert content == {"uri": NOTES_SKILL_URI, "mimeType": "text/markdown", "text": PLUGIN_SKILL.read_text(encoding="utf-8")}
    assert entry == {
        "uri": NOTES_SKILL_URI,
        "frontmatter": frontmatter(content["text"]),
        "resources": [{"uri": NOTES_SKILL_URI, "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}],
    }
    assert entry["frontmatter"]["name"] == "notes"

    for method in ("skills/get", "resources/read"):
        error = modern(dispatcher, method, uri=MISSING)["error"]
        assert error["code"] == INVALID_PARAMS and error["data"] == {"uri": MISSING}


def test_a_legacy_session_sees_no_skills() -> None:
    dispatcher = Dispatcher()
    initialized = legacy(dispatcher, "initialize", protocolVersion="2025-11-25", capabilities={})["result"]
    assert SKILLS_EXTENSION not in initialized["capabilities"]["extensions"]
    for method in ("skills/list", "skills/get"):
        assert legacy(dispatcher, method, uri=NOTES_SKILL_URI)["error"]["code"] == METHOD_NOT_FOUND
    assert legacy(dispatcher, "resources/read", uri=NOTES_SKILL_URI)["error"]["message"] == "Resource not found"


def test_the_packaged_skill_is_the_claude_plugin_skill_and_names_only_real_tools() -> None:
    packaged = files("notesctl").joinpath("mcp_assets", "skills", "notes", "SKILL.md").read_bytes()
    assert packaged == PLUGIN_SKILL.read_bytes()
    assert len(packaged) < 100_000  # Claude Code loads skill text files up to 100 KB
    text = packaged.decode("utf-8")
    assert set(frontmatter(text)) == {"name", "description"}
    with pytest.raises(ValueError):  # YAML the listing could misreport fails here, not in a client
        frontmatter("---\nname: notes\ndescription: >\n  folded\n---\nBody\n")
    assert set(re.findall(r"\bnotesctl_[a-z_]+", text)) <= set(MCP_TOOL_NAMES)


def test_the_spawned_server_serves_skills_to_modern_clients_only(live_mcp_clients) -> None:
    listed = live_mcp_clients[MODERN_VERSION].request("skills/list", {})["result"]
    assert [entry["uri"] for entry in listed["skills"]] == [NOTES_SKILL_URI]
    assert live_mcp_clients["2025-11-25"].request("skills/list", {})["error"]["code"] == METHOD_NOT_FOUND
