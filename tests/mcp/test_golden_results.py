"""Tool results carry the same JSON as the CLI, for both eras."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from tests.mcp.client import envelope_from_tool_payload


@pytest.mark.parametrize("protocol_version", ("2025-11-25", "2026-07-28"))
def test_search_recent_show_folders_match_cli_json(protocol_version: str, live_mcp_clients, mcp_env: dict[str, str], mcp_note_refs: dict[str, str]) -> None:
    client = live_mcp_clients[protocol_version]

    def cli(*argv: str):
        completed = subprocess.run([sys.executable, "-m", "notesctl", *argv, "--json"], check=True, capture_output=True, text=True, env=mcp_env, timeout=20)
        return json.loads(completed.stdout)

    def tool(name: str, arguments: dict):
        envelope = envelope_from_tool_payload(client.call_tool(name, arguments))
        assert envelope is not None and envelope["succeeded"] is True
        return envelope["result"]

    assert tool("notesctl_search", {"query": "Welcome", "limit": 5}) == cli("search", "--query=Welcome", "--limit", "5")
    # The tool always speaks the query language, with or without an account.
    assert [row["title"] for row in tool("notesctl_search", {"query": "tag:work"})] == ["Roadmap"]
    assert tool("notesctl_recent", {"limit": 5}) == cli("recent", "--limit", "5")
    assert tool("notesctl_folders", {}) == cli("folders", "--tree")
    show = tool("notesctl_show", {"note_id": mcp_note_refs["id"]})
    expected = cli("show", mcp_note_refs["id"])
    assert show["identifier"] == expected["identifier"] == mcp_note_refs["identifier"]
    assert show["folderIdentifier"] == expected["folderIdentifier"]
    assert show["markdown"] == expected["markdown"]
    assert isinstance(show["blocks"], list)
    status = tool("notesctl_sync_status", {"note_id": mcp_note_refs["id"]})
    assert status == cli("sync-status", "--note", mcp_note_refs["id"])
    # The synthetic store has no sync counters.
    assert (status["state"], status["reason"]) == ("unknown", "unsupported_schema")
