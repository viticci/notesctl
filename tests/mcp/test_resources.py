"""Resources: the widget, folders, doctor, and the note template."""

from __future__ import annotations

import json

from notesctl.mcp import UI_RESOURCE_URI
from notesctl.mcp.apps_metadata import widget_sha256
from notesctl.mcp.executor import Executor
from notesctl.mcp.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS
from notesctl.mcp.resources import RESOURCE_TEMPLATES, list_resources, read_resource
from notesctl.mcp.server import Dispatcher


def test_listing_gates_the_widget_on_apps_support() -> None:
    assert [item["uriTemplate"] for item in RESOURCE_TEMPLATES] == ["notesctl://note/{uuid}"]
    plain = [item["uri"] for item in list_resources(apps=False)]
    assert plain == ["notesctl://folders", "notesctl://doctor"]
    with_widget = list_resources(apps=True)
    assert [item["uri"] for item in with_widget] == [*plain, UI_RESOURCE_URI]
    assert with_widget[-1]["_meta"]["ui"]["csp"] == {"connectDomains": [], "resourceDomains": []}


def test_read_widget_folders_and_missing(mcp_note_refs: dict[str, str]) -> None:
    executor = Executor()
    try:
        widget = read_resource(UI_RESOURCE_URI, executor=executor)["contents"][0]
        assert widget["text"].startswith("<!DOCTYPE html>")
        # The address names this exact widget, so an app's cache cannot serve
        # an old one after an update; an address from before still resolves.
        assert UI_RESOURCE_URI == f"ui://notesctl/widget-{widget_sha256()[:12]}.html"
        earlier = read_resource("ui://notesctl/widget-v1.html", executor=executor)["contents"][0]
        assert earlier["text"] == widget["text"]
        assert widget["mimeType"] == "text/html;profile=mcp-app"
        assert widget["_meta"]["ui"]["permissions"] == {"clipboardWrite": {}}
        dispatcher = Dispatcher(executor=executor)
        folders = dispatcher.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "notesctl://folders"}})
        content = folders["result"]["contents"][0]
        assert content["mimeType"] == "application/json"
        assert any(item["name"] == "Notes" for item in json.loads(content["text"]))
        note = read_resource(f"notesctl://note/{mcp_note_refs['identifier']}", executor=executor)
        assert json.loads(note["contents"][0]["text"])["count"] == 1
        missing = dispatcher.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "notesctl://nope"}})
        assert missing["error"]["code"] == INVALID_PARAMS
    finally:
        executor.close()


def _read(dispatcher: Dispatcher, uri: str) -> dict:
    return dispatcher.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": uri}})


def test_a_missing_note_is_an_error_not_contents() -> None:
    executor = Executor()
    try:
        dispatcher = Dispatcher(executor=executor)
        for uri in ("notesctl://note/00000000-0000-0000-0000-000000000000", "notesctl://note/--output=/tmp/x"):
            response = _read(dispatcher, uri)
            assert "result" not in response, response
            # The same error the server gives any other URI it cannot serve.
            assert response["error"] == {"code": INVALID_PARAMS, "message": "Resource not found", "data": {"uri": uri}}
    finally:
        executor.close()


def test_a_failed_command_is_an_internal_error_but_a_doctor_report_is_still_served(monkeypatch) -> None:
    executor = Executor()
    outputs = {
        "folders": (1, '{"status":"error","code":"notes_store_error","message":"Notes store not readable"}', ""),
        "doctor": (1, '{"status":"error","store":{"readable":false}}', ""),
    }
    monkeypatch.setattr(executor, "_invoke", lambda argv, stdin_text: outputs[argv[0]])
    try:
        dispatcher = Dispatcher(executor=executor)
        folders = _read(dispatcher, "notesctl://folders")
        assert folders["error"] == {
            "code": INTERNAL_ERROR,
            "message": "Notes store not readable",
            "data": {"uri": "notesctl://folders", "exitCode": 1, "code": "notes_store_error"},
        }
        doctor = _read(dispatcher, "notesctl://doctor")
        assert json.loads(doctor["result"]["contents"][0]["text"]) == {"status": "error", "store": {"readable": False}}
        outputs["doctor"] = (1, "", "Traceback (most recent call last):\nRuntimeError: boom")
        crashed = _read(dispatcher, "notesctl://doctor")
        assert crashed["error"]["code"] == INTERNAL_ERROR and crashed["error"]["message"] == "RuntimeError: boom"
    finally:
        executor.close()


def test_a_folder_tree_larger_than_a_tool_result_is_served_whole(monkeypatch) -> None:
    # A resource is read on request and must be complete JSON; the tool-result cap would clip it.
    executor = Executor()
    folders = [{"identifier": f"{index:08X}-1CAE-43E3-8A28-566EE44FA2AE", "name": f"Folder {index}", "children": []} for index in range(800)]
    monkeypatch.setattr(executor, "_invoke", lambda argv, stdin_text: (0, json.dumps(folders), ""))
    try:
        content = _read(Dispatcher(executor=executor), "notesctl://folders")["result"]["contents"][0]
        assert json.loads(content["text"]) == folders
    finally:
        executor.close()
