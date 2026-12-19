from __future__ import annotations

from notesctl.mcp.jsonrpc import INVALID_PARAMS
from notesctl.mcp.prompts import get_prompt
from notesctl.mcp.server import Dispatcher


def test_prompts_get_requires_arguments_and_returns_messages() -> None:
    dispatcher = Dispatcher()
    dispatcher.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        }
    )
    listed = dispatcher.handle({"jsonrpc": "2.0", "id": 2, "method": "prompts/list", "params": {}})
    assert len(listed["result"]["prompts"]) == 3
    missing = dispatcher.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "prompts/get",
            "params": {"name": "summarize-note", "arguments": {}},
        }
    )
    assert missing["error"]["code"] == INVALID_PARAMS
    ok = get_prompt("summarize-note", {"note_id": "abc"})
    assert ok["messages"][0]["role"] == "user"
    assert "abc" in ok["messages"][0]["content"]["text"]
