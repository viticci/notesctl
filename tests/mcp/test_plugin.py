"""The Codex desktop plugin: descriptors, UI resource, settings, journaled writes, and packaging."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import stat
import struct
import sys
import time
from pathlib import Path

import pytest

from notesctl import VERSION
from notesctl.mcp import TASKS_EXTENSION, tasks
from notesctl.mcp import plugin as plugin_mod
from notesctl.mcp.apps_metadata import tool_ui_meta
from notesctl.mcp.catalog import TOOLS
from notesctl.mcp.executor import Executor
from notesctl.mcp.server import Dispatcher
from tests.mcp.client import StdioMCPClient
from tests.mcp.contract import MCP_TOOL_NAMES, mcp_serve_argv
from tests.mcp.test_protocol_eras import modern

REPO = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO / "plugins" / "notesctl"
APPS_CAPABILITIES = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
PLUGIN_TOOLS = [
    "open_workspace", "workspace_query", "search_mentions", "read_settings", "update_settings", "saved_searches",
    "save_search", "delete_search", "workspace_mutate", "export_notes", "save_attachment",
]


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Private plugin state and Downloads for one test."""

    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(tmp_path / "config" / "preferences.json"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    return tmp_path


@pytest.fixture
def dispatcher(isolated: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NOTESCTL_PLUGIN", "1")
    executor = Executor()
    yield Dispatcher(executor=executor)
    executor.close()


def _send(dispatcher: Dispatcher, method: str, params: dict | None = None) -> dict:
    return dispatcher.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def _call(dispatcher: Dispatcher, name: str, arguments: dict | None = None) -> dict:
    response = _send(dispatcher, "tools/call", {"name": name, "arguments": arguments or {}})
    assert "result" in response, response
    return response["result"]


def _initialize_apps(dispatcher: Dispatcher) -> dict:
    return _send(dispatcher, "initialize", {"protocolVersion": "2025-11-25", "capabilities": APPS_CAPABILITIES})["result"]


# ── Off by default ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "0", "true"])
def test_without_the_plugin_flag_the_server_surface_is_unchanged(value, monkeypatch):
    if value is None:
        monkeypatch.delenv("NOTESCTL_PLUGIN", raising=False)
    else:
        monkeypatch.setenv("NOTESCTL_PLUGIN", value)
    executor = Executor()
    try:
        dispatcher = Dispatcher(executor=executor)
        assert dispatcher.plugin is None
        initialized = _initialize_apps(dispatcher)
        listed = _send(dispatcher, "tools/list")["result"]
        resources = _send(dispatcher, "resources/list")["result"]["resources"]
    finally:
        executor.close()

    ui_meta = tool_ui_meta(apps=True, legacy_aliases=False)
    expected = [{**spec.descriptor(), "_meta": ui_meta} for spec in TOOLS]
    assert json.dumps(listed, sort_keys=False) == json.dumps({"tools": expected}, sort_keys=False)
    assert [tool["name"] for tool in listed["tools"]] == list(MCP_TOOL_NAMES)
    assert "openai/settings" not in initialized["capabilities"]["extensions"]
    assert not any("workspace" in item["uri"] for item in resources)


# ── Descriptors and the UI resource ──────────────────────────────────────────


def test_plugin_tools_follow_the_existing_tools_with_accurate_ui_metadata(dispatcher):
    capabilities = _initialize_apps(dispatcher)["capabilities"]
    assert capabilities["extensions"]["openai/settings"] == {"readTool": "read_settings", "updateTool": "update_settings"}

    tools = _send(dispatcher, "tools/list")["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert names == [*MCP_TOOL_NAMES, *PLUGIN_TOOLS]
    by_name = {tool["name"]: tool for tool in tools}
    for name in PLUGIN_TOOLS:
        meta = by_name[name]["_meta"]
        assert meta["ui"]["resourceUri"] == plugin_mod.UI_URI
        assert meta["ui"]["visibility"] == (["app", "model"] if name == "open_workspace" else ["app"])
    workspace = by_name["open_workspace"]
    assert workspace["title"] == "Notes"
    assert workspace["_meta"]["openai/ui"] == {"entrypoints": [{"type": "global"}]}
    assert workspace["icons"][0]["mimeType"] == "image/svg+xml"
    assert by_name["search_mentions"]["_meta"]["openai/extensions"] == {"mentions/search": {}}
    assert by_name["read_settings"]["annotations"]["readOnlyHint"] is True
    assert by_name["workspace_mutate"]["annotations"]["readOnlyHint"] is False
    assert by_name["workspace_mutate"]["annotations"]["destructiveHint"] is True
    assert by_name["export_notes"]["annotations"]["destructiveHint"] is False
    # notesctl_* results keep the compact result widget; the workspace is its own surface.
    assert by_name["notesctl_search"]["_meta"]["ui"]["resourceUri"] != plugin_mod.UI_URI


def test_model_tools_fit_codex_plugin_size_limit(dispatcher):
    """Codex silently hides plugin tools over 8,000 bytes each or 64,000 in all, shared with RemCTL's plugin.

    Sizes are counted as codex-rs/core/src/mcp_tool_exposure.rs does: every
    definition repeats the server instructions, cut to 1,000 bytes.
    """

    instructions = _initialize_apps(dispatcher)["instructions"].encode()[:1000].decode(errors="ignore")
    sizes = {}
    for tool in _send(dispatcher, "tools/list")["result"]["tools"]:
        if "model" not in tool["_meta"]["ui"].get("visibility", ["model"]):
            continue
        description = f"{tool['description']} This tool is part of plugin `NotesCTL`.".encode()[:1000].decode(errors="ignore")
        function = {"type": "function", "name": tool["name"], "description": description, "strict": False, "parameters": tool["inputSchema"]}
        definition = {"type": "namespace", "name": "mcp__notesctl__", "description": instructions, "tools": [function]}
        sizes[tool["name"]] = len(json.dumps(definition, ensure_ascii=False, separators=(",", ":")).encode())
    assert list(sizes) == [*MCP_TOOL_NAMES, "open_workspace"]
    assert max(sizes.values()) < 8_000
    assert sum(sizes.values()) <= 32_000, sorted(sizes.items(), key=lambda item: -item[1])[:5]


def test_limits_left_out_of_the_plugin_schemas_still_apply(dispatcher):
    for arguments, error in (
        ({"note_id": "x" * 129}, "Argument note_id is longer than 128 characters"),
        ({"note_id": "1", "extra": 1}, "Unknown argument: extra. Allowed: note_id, format, offset"),
    ):
        response = _send(dispatcher, "tools/call", {"name": "notesctl_show", "arguments": arguments})
        assert response["error"]["message"] == error


def test_workspace_ui_resource_names_its_exact_build(dispatcher):
    html = (REPO / "notesctl" / "mcp_assets" / "notesctl-workspace.html").read_text(encoding="utf-8")
    assert plugin_mod.UI_URI == f"ui://notesctl/workspace-{hashlib.sha256(html.encode()).hexdigest()[:12]}.html"

    listed = _send(dispatcher, "resources/list")["result"]["resources"]
    assert {"uri": plugin_mod.UI_URI, "mimeType": "text/html;profile=mcp-app"}.items() <= listed[-1].items()
    [content] = _send(dispatcher, "resources/read", {"uri": plugin_mod.UI_URI})["result"]["contents"]
    assert content["text"] == html and content["mimeType"] == "text/html;profile=mcp-app"
    assert content["_meta"] == {
        "ui": {"csp": {"connectDomains": [], "resourceDomains": []}, "permissions": {"clipboardWrite": {}}},
        "openai/ui": {"preferredDisplayMode": "fullscreen", "availableDisplayModes": ["inline", "fullscreen"]},
    }
    # A view opened before an update asks for its old build; it gets the current one.
    [stale] = _send(dispatcher, "resources/read", {"uri": "ui://notesctl/workspace-000000000000.html"})["result"]["contents"]
    assert stale["uri"] == "ui://notesctl/workspace-000000000000.html" and stale["text"] == html
    malformed = _send(dispatcher, "resources/read", {"uri": "ui://notesctl/workspace-latest.html"})
    assert malformed["error"]["message"] == "Resource not found"


# ── Reads ────────────────────────────────────────────────────────────────────


def test_open_workspace_returns_settings_bootstrap_and_the_note_to_open(dispatcher):
    result = _call(dispatcher, "open_workspace", {"identifier": "note-Welcome"})
    structured = result["structuredContent"]

    assert result["isError"] is False
    assert structured["surface"] == "workspace" and structured["open"] == {"identifier": "note-Welcome"}
    assert structured["settings"] == plugin_mod.SETTINGS_DEFAULTS
    assert structured["bootstrap"]["counts"]["all"] == 5  # the basic store's Quick Note isn't in All
    assert result["content"][0]["text"].startswith("Opened the Notes workspace")
    assert result["_meta"]["notesctl/surface"] == "open_workspace"


def test_workspace_query_and_mentions_pass_through_host_reads(dispatcher, mcp_store):
    page = _call(dispatcher, "workspace_query", {"operation": "list", "view": "pinned"})["structuredContent"]
    assert [row["title"] for row in page["items"]] == ["Welcome"]

    detail = _call(dispatcher, "workspace_query", {"operation": "detail", "identifier": "note-Welcome"})["structuredContent"]
    assert detail["identifier"] == "note-Welcome" and str(mcp_store.parent) not in json.dumps(detail)

    failed = _call(dispatcher, "workspace_query", {"operation": "list", "view": "search", "query": "has:nothing"})
    assert failed["isError"] is True and failed["structuredContent"]["code"] == "invalid_query"
    refused = _call(dispatcher, "workspace_query", {"operation": "attachment", "identifier": "att-welcome"})
    assert refused["isError"] is True and refused["structuredContent"]["code"] == "invalid_argument"

    # Desktop hosts add a navigation path to mention searches.
    mentions = _call(dispatcher, "search_mentions", {"query": "groc", "path": ["notes"]})["structuredContent"]
    assert mentions["items"][0]["uri"] == "notesctl://note/note-Groceries"


def test_note_and_folder_resources_give_the_model_real_content(dispatcher):
    [note] = _send(dispatcher, "resources/read", {"uri": "notesctl://note/note-Welcome"})["result"]["contents"]
    compact = json.loads(note["text"])
    assert note["mimeType"] == "application/json"
    assert compact["title"] == "Welcome" and "Welcome to NotesCTL" in compact["markdown"]
    assert compact["truncated"] is False and compact["deepLink"].startswith("applenotes://")

    [folder] = _send(dispatcher, "resources/read", {"uri": "notesctl://folder/folder-projects"})["result"]["contents"]
    listing = json.loads(folder["text"])
    assert listing["folder"]["name"] == "Projects" and [row["title"] for row in listing["items"]] == ["Roadmap"]

    for uri in ("notesctl://note/00000000-0000-0000-0000-000000000000", "notesctl://folder/nope", "notesctl://note/--json"):
        assert _send(dispatcher, "resources/read", {"uri": uri})["error"]["message"] == "Resource not found"


# ── Settings and saved searches ──────────────────────────────────────────────


def test_settings_persist_privately_and_reject_invalid_values(dispatcher, isolated, monkeypatch):
    updated = _call(dispatcher, "update_settings", {"set": {"theme": "dark", "refreshSeconds": 120}})["structuredContent"]
    assert updated["values"]["theme"] == "dark" and updated["values"]["refreshSeconds"] == 120
    assert {item["property"] for group in updated["layout"] for item in group["items"]} == set(plugin_mod.SETTINGS_DEFAULTS)

    rejected = _call(dispatcher, "update_settings", {"set": {"refreshSeconds": 5}})
    assert rejected["isError"] is True and rejected["structuredContent"]["code"] == "invalid_argument"
    assert _call(dispatcher, "update_settings", {"set": {"font": "x"}})["isError"] is True

    directory = isolated / "config" / "desktop"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / "settings.json").stat().st_mode) == 0o600
    executor = Executor()
    try:
        fresh = Dispatcher(executor=executor)
        values = _call(fresh, "read_settings")["structuredContent"]["values"]
    finally:
        executor.close()
    assert values == {**plugin_mod.SETTINGS_DEFAULTS, "theme": "dark", "refreshSeconds": 120}

    (directory / "settings.json").write_text('{"theme": "neon", "density": "compact"}')
    values = _call(dispatcher, "read_settings")["structuredContent"]["values"]
    assert values["theme"] == "system" and values["density"] == "compact"


def test_saved_searches_add_update_delete_and_validate_queries(dispatcher, monkeypatch):
    first = _call(dispatcher, "save_search", {"name": "Work", "query": 'folder:"Work"'})["structuredContent"]["items"]
    [item] = first
    renamed = _call(dispatcher, "save_search", {"id": item["id"], "name": "Office", "query": "tag:work"})
    assert renamed["structuredContent"]["items"] == [{"id": item["id"], "name": "Office", "query": "tag:work"}]
    invalid = _call(dispatcher, "save_search", {"name": "Bad", "query": "has:nothing"})
    assert invalid["isError"] is True and invalid["structuredContent"]["code"] == "invalid_query"

    monkeypatch.setattr(plugin_mod, "MAX_SAVED_SEARCHES", 1)
    assert _call(dispatcher, "save_search", {"name": "Two", "query": "pinned"})["structuredContent"]["code"] == "too_many_searches"
    assert _call(dispatcher, "delete_search", {"id": item["id"]})["structuredContent"]["items"] == []
    assert _call(dispatcher, "saved_searches")["structuredContent"]["items"] == []


# ── workspace_mutate ─────────────────────────────────────────────────────────


def test_mutate_runs_each_operation_once_and_refuses_reused_ids(dispatcher, isolated, monkeypatch):
    calls: list[dict] = []

    def fake_run_tool(tool, arguments, _context, _request_id):
        calls.append({"name": tool, "arguments": arguments})
        return {"content": [{"type": "text", "text": "{}"}], "structuredContent": {"succeeded": True, "n": len(calls)}, "isError": False}

    monkeypatch.setattr(dispatcher.plugin, "_run_tool", fake_run_tool)
    arguments = {"note_uuid": "11111111-1111-4111-8111-111111111111", "folder_identifier": "folder-notes"}
    request = {"operationId": "pin-000000000001", "tool": "notesctl_pin", "arguments": arguments}

    first = _call(dispatcher, "workspace_mutate", request)
    again = _call(dispatcher, "workspace_mutate", request)
    assert first["structuredContent"] == again["structuredContent"] == {"succeeded": True, "n": 1}
    assert calls == [{"name": "notesctl_pin", "arguments": arguments}]

    conflict = _call(dispatcher, "workspace_mutate", {**request, "tool": "notesctl_unpin"})
    assert conflict["structuredContent"]["code"] == "operation_conflict" and len(calls) == 1

    journal = isolated / "config" / "desktop" / "operations.json"
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    entries = json.loads(journal.read_text())
    entries["pin-000000000002"] = {"digest": entries["pin-000000000001"]["digest"], "tool": "notesctl_pin"}
    journal.write_text(json.dumps(entries))
    started = _call(dispatcher, "workspace_mutate", {**request, "operationId": "pin-000000000002"})
    assert started["structuredContent"]["code"] == "operation_in_progress" and len(calls) == 1


def test_mutate_keeps_the_result_of_a_slow_change_not_a_task_id(dispatcher, isolated, monkeypatch):
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0)
    monkeypatch.setattr(dispatcher.executor, "_invoke", lambda *_args: time.sleep(0.2) or (0, "{}", ""))
    arguments = {"note_uuid": "11111111-1111-4111-8111-111111111111", "folder_identifier": "folder-notes"}
    request = {"operationId": "pin-000000000001", "tool": "notesctl_pin", "arguments": arguments}
    params = {"name": "workspace_mutate", "arguments": request}
    result = dispatcher.handle(modern("tools/call", params, capabilities={"extensions": {TASKS_EXTENSION: {}}}))["result"]
    assert result["resultType"] == "complete" and result["structuredContent"]["succeeded"] is True
    kept = json.loads((isolated / "config" / "desktop" / "operations.json").read_text())["pin-000000000001"]["result"]
    assert kept["structuredContent"] == result["structuredContent"]


def test_a_cancelled_export_writes_no_file(dispatcher, isolated, monkeypatch):
    ran: list = []
    monkeypatch.setattr(dispatcher.executor, "_invoke", lambda argv, _stdin: ran.append(argv) or (0, "{}", ""))
    dispatcher.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    export = {"name": "export_notes", "arguments": {"identifiers": ["note-Welcome"], "format": "json"}}
    assert _send(dispatcher, "tools/call", export) is None
    assert ran == [] and not (isolated / "home" / "Downloads").exists()


@pytest.mark.parametrize(
    ("request_fields", "code"),
    [
        ({"tool": "notesctl_run", "arguments": {"args": ["stats"]}}, "invalid_argument"),
        ({"tool": "notesctl_show", "arguments": {"note_id": "1"}}, "invalid_argument"),
        ({"operationId": "short", "tool": "notesctl_pin", "arguments": {}}, "invalid_argument"),
        ({"operationId": "bad id with spaces", "tool": "notesctl_pin", "arguments": {"note_uuid": "x", "folder_identifier": "y"}}, "invalid_operation_id"),
        ({"tool": "notesctl_pin", "arguments": {"note_uuid": "x"}}, "invalid_argument"),
        ({"tool": "notesctl_create", "arguments": {"title": "x", "blocks": [{"type": "attachment", "file": "/etc/hosts"}]}}, "invalid_argument"),
        (
            {"tool": "notesctl_attach_file", "arguments": {"note_uuid": "x", "folder_identifier": "y", "mac_path": "/Users/x/a.pdf"}},
            "mac_path_refused",
        ),
    ],
)
def test_mutate_refuses_tools_outside_the_allowlist_and_invalid_arguments_before_journaling(
    dispatcher, isolated, monkeypatch, request_fields, code
):
    monkeypatch.setattr(dispatcher.plugin, "_run_tool", lambda *_args: pytest.fail("nothing may run"))
    result = _call(dispatcher, "workspace_mutate", {"operationId": "op-000000000001", **request_fields})
    assert result["isError"] is True and result["structuredContent"]["code"] == code
    journal = isolated / "config" / "desktop" / "operations.json"
    assert not journal.exists() or "op-000000000001" not in json.loads(journal.read_text())


def test_mutate_routes_through_the_normal_tool_path_end_to_end(tmp_path: Path, mcp_env: dict[str, str]):
    """A real server with a stand-in private helper: one upload reaches it once, however often it is retried."""

    script = tmp_path / "notesctl-private"
    script.write_text(
        f"#!{sys.executable}\nimport runpy, sys\nsys.path.insert(0, {str(REPO)!r})\n"
        "runpy.run_module('tests.mcp.fake_private_helper', run_name='__main__')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    log = tmp_path / "helper.log"
    env = {
        **mcp_env,
        "HOME": str(tmp_path),
        "NOTESCTL_PLUGIN": "1",
        "NOTESCTL_PRIVATE_PATH": str(script),
        "NOTESCTL_PREFERENCES": str(tmp_path / "config" / "preferences.json"),
        "FAKE_PRIVATE_LOG": str(log),
        "FAKE_PRIVATE_SCENARIO": "{}",
    }
    request = {
        "operationId": "upload-00000001",
        "tool": "notesctl_attach_file",
        "arguments": {
            "note_uuid": "0A1B2C3D-0000-4000-8000-000000000042",
            "folder_identifier": "folder-notes",
            "data_base64": base64.b64encode(b"%PDF-1.4 fixture\n").decode(),
            "filename": "report.pdf",
        },
    }
    with StdioMCPClient(mcp_serve_argv(), env=env, default_timeout=30.0) as client:
        client.handshake()
        first = client.call_tool("workspace_mutate", request)["result"]
        second = client.call_tool("workspace_mutate", request)["result"]
    writes = [json.loads(line) for line in log.read_text().splitlines()]
    writes = [item for item in writes if item["action"] != "protocol_version"]

    assert first["isError"] is False and first["structuredContent"]["result"]["attachmentIdentifier"] == "ATTACHMENT-1"
    assert second["structuredContent"] == first["structuredContent"]
    assert [item["action"] for item in writes] == ["add_attachment"]


# ── Downloads ────────────────────────────────────────────────────────────────


def test_save_attachment_and_export_create_new_files_in_downloads(dispatcher, isolated):
    downloads = isolated / "home" / "Downloads"
    first = _call(dispatcher, "save_attachment", {"identifier": "att-welcome"})["structuredContent"]
    second = _call(dispatcher, "save_attachment", {"identifier": "att-welcome"})["structuredContent"]
    assert (first["filename"], second["filename"]) == ("hello.jpg", "hello 2.jpg")
    assert Path(first["path"]).read_bytes() == b"welcome-image-bytes" == Path(second["path"]).read_bytes()
    assert Path(first["path"]).parent == downloads
    assert stat.S_IMODE(Path(first["path"]).stat().st_mode) == 0o600
    missing = _call(dispatcher, "save_attachment", {"identifier": "att-link-card"})
    assert missing["structuredContent"]["code"] == "attachment_unavailable"

    exported = _call(dispatcher, "export_notes", {"identifiers": ["note-Welcome"], "format": "markdown"})["structuredContent"]
    assert exported["count"] == 1 and exported["filename"] == "Welcome.md"
    assert Path(exported["path"]).read_text().startswith("# Welcome")
    both = _call(dispatcher, "export_notes", {"identifiers": ["note-Welcome"], "folderId": 3, "format": "json"})
    assert both["structuredContent"]["code"] == "invalid_argument"
    assert sorted(path.name for path in downloads.iterdir()) == ["Welcome.md", "hello 2.jpg", "hello.jpg"]



def test_markdown_export_offers_and_uses_saved_templates(dispatcher, isolated, monkeypatch):
    from notesctl.template_store import TemplateStore

    # The isolated HOME is where the workspace looks for saved templates.
    monkeypatch.delenv("NOTESCTL_TEMPLATE_DIR", raising=False)
    TemplateStore().save("site", {
        "schemaVersion": 1, "extends": "standard-markdown", "description": "Site titles",
        "rules": {"block.title": {"mode": "wrap", "before": "<h1>", "after": "</h1>", "join": "paragraph"}},
    })
    opened = _call(dispatcher, "open_workspace", {})["structuredContent"]
    assert opened["templates"] == [{"name": "site", "description": "Site titles"}]

    exported = _call(dispatcher, "export_notes", {"identifiers": ["note-Welcome"], "format": "markdown", "template": "site"})
    text = Path(exported["structuredContent"]["path"]).read_text()
    assert text.startswith("<h1>Welcome</h1>")
    # Only the Markdown file reaches Downloads, so it must not link to attachment files.
    assert "Media/" not in text
    html = _call(dispatcher, "export_notes", {"identifiers": ["note-Welcome"], "format": "html", "template": "site"})
    assert html["structuredContent"]["code"] == "invalid_argument"
    missing = _call(dispatcher, "export_notes", {"identifiers": ["note-Welcome"], "format": "markdown", "template": "gone"})
    assert missing["structuredContent"]["code"] == "template_not_found"

# ── Packaging ────────────────────────────────────────────────────────────────


def _load_fingerprint():
    spec = importlib.util.spec_from_file_location("plugin_fingerprint", REPO / "scripts" / "plugin_fingerprint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_plugin_fingerprint_is_current():
    fingerprint = _load_fingerprint()
    assert fingerprint.recorded() == fingerprint.fingerprint(), "Run scripts/plugin_fingerprint.py --write"


def test_plugin_package_matches_the_release_and_launches_without_absolute_paths():
    manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text())
    assert manifest["name"] == "notesctl" and manifest["version"] == VERSION
    interface = manifest["extensions"]["com.openai"]["interface"]
    for key in ("composerIcon", "logo", "logoDark"):
        assert (PLUGIN_DIR / interface[key]).is_file()
    assert (PLUGIN_DIR / manifest["extensions"]["com.openai"]["onboardingSkill"]).is_file()
    png = (PLUGIN_DIR / "assets" / "icon.png").read_bytes()
    assert png.startswith(b"\x89PNG") and struct.unpack(">II", png[16:24]) == (512, 512)
    assert (PLUGIN_DIR / "assets" / "navigation.svg").read_text().strip() == plugin_mod.NAVIGATION_SVG

    server = json.loads((PLUGIN_DIR / "mcp.json").read_text())["mcpServers"]["notesctl"]
    # The Agent Plugins loader rejects absolute stdio command paths.
    assert server["command"] == "sh" and server["args"][0] == "-c" and "--client" not in server["args"][1]
    assert server["env"]["NOTESCTL_PLUGIN"] == "1"

    marketplace = json.loads((REPO / ".agents" / "plugins" / "marketplace.json").read_text())
    [entry] = marketplace["plugins"]
    assert marketplace["name"] == "notesctl-local" and entry["source"] == {"source": "local", "path": "./plugins/notesctl"}
    for skill in ("onboarding", "notes"):
        text = (PLUGIN_DIR / "skills" / skill / "SKILL.md").read_text()
        assert text.startswith(f"---\nname: {skill}\n")
