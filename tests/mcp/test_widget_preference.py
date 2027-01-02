"""The mcp.widget preference: full, compact, and off, everywhere an app looks for the widget."""

from __future__ import annotations

import hashlib
import json
import threading

import pytest

from notesctl import preferences
from notesctl.mcp import APPS_EXTENSION, APPS_MIME_TYPE, TASKS_EXTENSION, UI_META_KEY, UI_RESOURCE_URI, tasks
from notesctl.mcp import apps_metadata as apps
from notesctl.mcp import plugin
from notesctl.mcp.executor import Executor
from notesctl.mcp.http_transport import LOOPBACK_HOSTS, MCPHTTPServer
from notesctl.mcp.jsonrpc import INVALID_PARAMS
from notesctl.mcp.protocol import LEGACY_VERSIONS, MODERN_VERSION
from notesctl.mcp.server import Dispatcher
from tests.mcp.client import ENVELOPE_KEYS
from tests.mcp.test_http_transport import AUTH, TOKEN, call
from tests.mcp.test_protocol_eras import initialize, modern
from tests.mcp.test_tasks import wait_until
from tests.mcp.test_uploads import attach, inline

APPS = {"extensions": {APPS_EXTENSION: {"mimeTypes": [APPS_MIME_TYPE]}}}
FOLDERS = {"name": "notesctl_folders", "arguments": {}}
LINKAGE = ("ui://notesctl/widget-", "resourceUri", "openai/", UI_META_KEY, APPS_EXTENSION, "mcp-app")


@pytest.fixture(autouse=True)
def own_preferences(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(tmp_path / "preferences.json"))
    monkeypatch.delenv("NOTESCTL_PLUGIN", raising=False)


@pytest.fixture
def executor():
    executor = Executor()
    yield executor
    executor.close()


def connect(dispatcher: Dispatcher, version: str, capabilities: dict):
    """The handshake's result and a function that sends one request in that era."""

    if version == MODERN_VERSION:
        def send(method, params=None):
            return dispatcher.handle(modern(method, params, capabilities=capabilities))

        return send("server/discover")["result"], send
    hello = initialize(version)
    hello["params"]["capabilities"] = capabilities
    return dispatcher.handle(hello)["result"], lambda method, params=None: dispatcher.handle(
        {"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}
    )


def assert_unlinked(message: dict) -> None:
    text = json.dumps(message)
    for marker in LINKAGE:
        assert marker not in text, marker


@pytest.mark.parametrize(
    ("version", "capabilities"),
    [*((version, caps) for version in LEGACY_VERSIONS for caps in (APPS, {})), (MODERN_VERSION, APPS)],
)
def test_off_removes_the_widget_everywhere_and_keeps_results(executor, version, capabilities):
    _, send = connect(Dispatcher(executor=executor), version, capabilities)
    linked = send("tools/call", FOLDERS)["result"]["structuredContent"]
    assert linked["profile"]

    preferences.set_value("mcp.widget", "off")
    hello, send = connect(Dispatcher(executor=executor), version, capabilities)
    tools = send("tools/list")["result"]
    resources = send("resources/list")["result"]
    result = send("tools/call", FOLDERS)["result"]
    refused = send("tools/call", attach(file=inline(size=3)))["result"]

    for message in (hello, tools, resources, result, refused):
        assert_unlinked(message)
    assert all("_meta" not in tool for tool in tools["tools"])
    assert set(result["structuredContent"]) == set(ENVELOPE_KEYS)
    assert result["structuredContent"]["result"] == linked["result"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert refused["isError"] is True
    for uri in (UI_RESOURCE_URI, "ui://notesctl/widget-v1.html", apps.widget_uri("compact")):
        assert send("resources/read", {"uri": uri})["error"]["code"] == INVALID_PARAMS
    assert "result" in send("resources/read", {"uri": "notesctl://folders"})


def test_off_reaches_tasks_and_a_running_http_endpoint(executor, monkeypatch):
    httpd = MCPHTTPServer(("127.0.0.1", 0), token=TOKEN, allowed_hosts=LOOPBACK_HOSTS, executor=executor)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(method, params=None):
        headers = {**AUTH, "MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": method}
        if params:
            headers["Mcp-Name"] = params.get("name") or params["uri"]
        return call(httpd.server_address[1], body=modern(method, params, capabilities=APPS), headers=headers)[2]

    try:
        assert post("tools/call", FOLDERS)["result"]["_meta"]["ui"]["resourceUri"] == UI_RESOURCE_URI
        preferences.set_value("mcp.widget", "off")
        for method, params in (("server/discover", None), ("tools/list", None), ("resources/list", None), ("tools/call", FOLDERS)):
            assert_unlinked(post(method, params)["result"])
        assert post("resources/read", {"uri": UI_RESOURCE_URI})["error"]["code"] == INVALID_PARAMS
    finally:
        httpd.shutdown()
        httpd.server_close()

    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.01)
    release = threading.Event()
    monkeypatch.setattr(executor, "_invoke", lambda argv, stdin_text: (release.wait(5) and 0, "[]", ""))
    dispatcher = Dispatcher(executor=executor)
    both = {"extensions": {**APPS["extensions"], TASKS_EXTENSION: {}}}
    created = dispatcher.handle(modern("tools/call", FOLDERS, capabilities=both))["result"]
    release.set()
    finished = wait_until(dispatcher, created["taskId"], "completed")
    assert finished["result"]["structuredContent"]["succeeded"] is True
    assert_unlinked(created)
    assert_unlinked(finished)


@pytest.mark.parametrize(("version", "capabilities"), [("2025-11-25", APPS), ("2025-11-25", {}), (MODERN_VERSION, APPS)])
def test_compact_serves_its_own_page_at_its_own_address(executor, version, capabilities):
    preferences.set_value("mcp.widget", "compact")
    hello, send = connect(Dispatcher(executor=executor), version, capabilities)
    assert APPS_EXTENSION in hello["capabilities"]["extensions"]
    result = send("tools/call", FOLDERS)["result"]
    uri = result["_meta"]["ui/resourceUri"]
    page = send("resources/read", {"uri": uri})["result"]["contents"][0]["text"]

    digest = hashlib.sha256(page.encode()).hexdigest()
    assert uri == f"ui://notesctl/widget-compact-{digest[:12]}.html"
    assert '<html lang="en" data-mrw-layout="compact">' in page
    assert result["_meta"]["openai/outputTemplate"] == uri
    assert result["_meta"][UI_META_KEY]["toolName"] == "notesctl_folders"
    for tool in send("tools/list")["result"]["tools"]:
        assert tool["_meta"]["ui/resourceUri"] == uri
    if capabilities:
        assert result["structuredContent"]["ui"]["resourceUri"] == uri
        listed = send("resources/list")["result"]["resources"][-1]
        assert listed["uri"] == uri and listed["_meta"]["notesctl/widgetSha256"] == digest
    assert send("resources/read", {"uri": "ui://notesctl/widget-compact-0ld.html"})["result"]["contents"][0]["text"] == page


def test_full_is_the_default(executor):
    def surface():
        hello, send = connect(Dispatcher(executor=executor), "2025-11-25", APPS)
        return hello, send("tools/list"), send("resources/list"), send("tools/call", FOLDERS)["result"]["_meta"]

    default = surface()
    preferences.set_value("mcp.widget", "full")
    assert surface() == default
    assert default[3]["ui"]["resourceUri"] == UI_RESOURCE_URI


def test_off_leaves_the_chatgpt_workspace_linked(executor, monkeypatch):
    monkeypatch.setenv("NOTESCTL_PLUGIN", "1")
    preferences.set_value("mcp.widget", "off")
    hello, send = connect(Dispatcher(executor=executor), "2025-11-25", APPS)
    assert APPS_EXTENSION in hello["capabilities"]["extensions"]
    tools = {tool["name"]: tool for tool in send("tools/list")["result"]["tools"]}
    assert_unlinked(tools["notesctl_search"])
    for name in plugin.TOOL_NAMES:
        assert tools[name] == plugin.DESCRIPTORS_BY_NAME[name]
    uris = [item["uri"] for item in send("resources/list")["result"]["resources"]]
    assert plugin.UI_URI in uris and UI_RESOURCE_URI not in uris
    assert "result" in send("resources/read", {"uri": plugin.UI_URI})
    opened = send("tools/call", {"name": "open_workspace", "arguments": {}})["result"]
    assert opened["isError"] is False and opened["_meta"]["ui"]["resourceUri"] == plugin.UI_URI

    monkeypatch.setattr(executor, "_invoke", lambda argv, stdin_text: (0, '{"status":"updated"}', ""))
    change = {
        "operationId": "pin-000000000001",
        "tool": "notesctl_pin",
        "arguments": {"note_uuid": "11111111-1111-4111-8111-111111111111", "folder_identifier": "folder-notes"},
    }
    changed = send("tools/call", {"name": "workspace_mutate", "arguments": change})["result"]
    assert changed["structuredContent"]["result"] == {"status": "updated"}
    assert changed["_meta"]["ui"]["resourceUri"] == plugin.UI_URI
