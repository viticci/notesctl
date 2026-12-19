from __future__ import annotations

import json

from notesctl.mcp.completions import complete
from notesctl.mcp.executor import Executor
from notesctl.mcp.jsonrpc import INVALID_PARAMS
from notesctl.mcp.server import Dispatcher


def test_complete_folders_accounts_and_tags() -> None:
    executor = Executor()
    dispatcher = Dispatcher(executor=executor)
    try:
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
        folders = complete(
            {
                "ref": {"type": "ref/prompt", "name": "compose-note"},
                "argument": {"name": "folder", "value": "No"},
            },
            executor=executor,
        )
        values = folders["completion"]["values"]
        assert any("Notes" in item for item in values)
        accounts = dispatcher.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "completion/complete",
                "params": {
                    "ref": {"type": "ref/prompt", "name": "compose-note"},
                    "argument": {"name": "account", "value": ""},
                },
            }
        )
        assert accounts["result"]["completion"]["values"]
        tags = complete(
            {
                "ref": {"type": "ref/prompt", "name": "compose-note"},
                "argument": {"name": "tag", "value": ""},
            },
            executor=executor,
        )
        assert isinstance(tags["completion"]["values"], list)
        unknown = complete(
            {
                "ref": {"type": "ref/prompt", "name": "compose-note"},
                "argument": {"name": "query", "value": "x"},
            },
            executor=executor,
        )
        assert unknown["completion"]["values"] == []
        missing = dispatcher.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "completion/complete",
                "params": {"argument": {"name": "folder", "value": "N"}},
            }
        )
        assert missing["error"]["code"] == INVALID_PARAMS
    finally:
        executor.close()


def test_completions_offer_only_names_and_identifiers_not_other_row_strings() -> None:
    # Folder rows also carry kinds, paths, account names, and smart-folder queries;
    # none of those is a folder, and a tag's identifier is not a tag name.
    executor = Executor()

    def values(name: str) -> list[str]:
        request = {"ref": {"type": "ref/prompt", "name": "compose-note"}, "argument": {"name": name, "value": ""}}
        return complete(request, executor=executor)["completion"]["values"]

    try:
        assert values("folder") == [
            "Notes", "folder-notes", "Projects", "folder-projects", "Sub", "folder-sub",
            "Trash", "folder-trash", "Recent", "smart-1",
        ]
        assert values("account") == ["iCloud", "acct-1"]
        assert values("tag") == ["personal", "work"]
    finally:
        executor.close()


def test_folder_completion_reads_a_tree_larger_than_a_tool_result(monkeypatch) -> None:
    executor = Executor()
    folders = [{"identifier": f"{index:08X}-1CAE-43E3-8A28-566EE44FA2AE", "name": f"Folder {index}", "children": []} for index in range(800)]
    monkeypatch.setattr(executor, "_invoke", lambda argv, stdin_text: (0, json.dumps(folders), ""))
    try:
        request = {"ref": {"type": "ref/prompt", "name": "compose-note"}, "argument": {"name": "folder", "value": "Folder 799"}}
        assert complete(request, executor=executor)["completion"]["values"] == ["Folder 799"]
    finally:
        executor.close()
