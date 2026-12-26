"""The live server, spawned as an AI app would, across every protocol version."""

from __future__ import annotations

import pytest

from tests.mcp.client import ALL_PROTOCOL_VERSIONS, ENVELOPE_KEYS, envelope_from_tool_payload, tools_from_list_result
from tests.mcp.contract import CHEAP_READ_TOOLS, MCP_TOOL_NAMES, arguments_for_tool
from tests.mcp.schema import validate_jsonschema

# Era only changes the result wrapper, so the per-tool matrix runs on one version per era.
TOOL_MATRIX_VERSIONS = ("2025-11-25", "2026-07-28")


@pytest.mark.parametrize("protocol_version", ALL_PROTOCOL_VERSIONS)
def test_handshake_and_tool_surface_for_each_version(protocol_version: str, live_mcp_clients) -> None:
    client = live_mcp_clients[protocol_version]
    assert client.server_info["name"] == "notesctl"
    names = [tool["name"] for tool in tools_from_list_result(client.list_tools())]
    assert names == list(MCP_TOOL_NAMES)


@pytest.mark.parametrize("protocol_version", TOOL_MATRIX_VERSIONS)
@pytest.mark.parametrize("tool_name", MCP_TOOL_NAMES)
def test_every_tool_call_matches_its_output_schema(protocol_version: str, tool_name: str, live_mcp_clients, mcp_note_refs) -> None:
    client = live_mcp_clients[protocol_version]
    tool = next(item for item in tools_from_list_result(client.list_tools()) if item["name"] == tool_name)
    payload = client.call_tool(tool_name, arguments_for_tool(tool_name, tool["inputSchema"], mcp_note_refs), timeout=8.0)
    if tool_name not in CHEAP_READ_TOOLS:  # called without arguments, so refused before the CLI runs
        missing = tool["inputSchema"]["required"][0]
        assert payload.get("error") == {"code": -32602, "message": f"Missing required argument: {missing}"}
        return
    assert "error" not in payload, payload
    envelope = envelope_from_tool_payload(payload)
    assert envelope is not None, f"{tool_name} returned no envelope: {payload}"
    assert envelope["tool"] == tool_name
    assert not validate_jsonschema({key: envelope[key] for key in ENVELOPE_KEYS}, tool["outputSchema"])
    if tool_name == "notesctl_transcribe":  # asked for a note that does not exist
        assert envelope["result"]["message"] == "No active note found: note-missing-transcribe"
    elif tool_name == "notesctl_capabilities":  # its exit code says whether this Mac has the native helper
        assert "features" in envelope["result"]
    else:
        assert envelope["succeeded"] is True, envelope
    if protocol_version == "2026-07-28":
        assert payload["result"]["resultType"] == "complete"
    else:
        assert "resultType" not in payload["result"]


@pytest.mark.parametrize("protocol_version", TOOL_MATRIX_VERSIONS)
def test_resources_prompts_and_completion(protocol_version: str, live_mcp_clients) -> None:
    client = live_mcp_clients[protocol_version]
    resources = client.list_resources(timeout=5.0)["result"]["resources"]
    assert [item["uri"] for item in resources] == ["notesctl://folders", "notesctl://doctor"]  # no Apps negotiated
    widget = client.read_resource("ui://notesctl/widget-v1.html", timeout=5.0)["result"]["contents"][0]
    assert widget["text"].startswith("<!DOCTYPE html>")
    prompts = client.list_prompts(timeout=5.0)["result"]["prompts"]
    assert [item["name"] for item in prompts] == ["triage-recent", "summarize-note", "compose-note"]
    completion = client.complete({"type": "ref/prompt", "name": "compose-note"}, {"name": "folder", "value": "No"}, timeout=5.0)
    assert "Notes" in completion["result"]["completion"]["values"]
