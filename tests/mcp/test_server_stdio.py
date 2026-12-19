"""The dispatcher over the stdio loop: framing, tool results, widget hints, concurrency, probe."""

from __future__ import annotations

import gzip
import io
import json
import os
import sys
import threading
import time

import pytest

from notesctl.mcp import APPS_EXTENSION, APPS_MIME_TYPE, UI_META_KEY, UI_RESOURCE_URI
from notesctl.mcp.catalog import TOOLS_BY_NAME
from notesctl.mcp.executor import Executor
from notesctl.mcp.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND, encode
from notesctl.mcp.protocol import MODERN_VERSION, PROTOCOL_VERSION_META
from notesctl.mcp.schema import validate_arguments
from notesctl.mcp.server import Dispatcher
from notesctl.mcp.transport_stdio import hijack_stdout, serve_stdio
from tests.proto_builders import build_attribute_run, build_note_store_proto
from tests.fixtures import StoreBuilder
from tests.mcp.contract import MCP_TOOL_NAMES, checklist_rows

APPS_CAPABILITIES = {"extensions": {APPS_EXTENSION: {"mimeTypes": [APPS_MIME_TYPE]}}}


def initialize(version: str = "2025-06-18", capabilities: dict | None = None) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": version, "capabilities": capabilities or {}, "clientInfo": {"name": "t", "version": "0"}},
    }


def modern(method: str, params: dict | None = None, *, request_id: int = 1, capabilities: dict | None = None) -> dict:
    body = dict(params or {})
    body["_meta"] = {
        PROTOCOL_VERSION_META: MODERN_VERSION,
        "io.modelcontextprotocol/clientCapabilities": capabilities or {},
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "0"},
    }
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": body}


def call(name: str, arguments: dict, *, request_id: int = 2) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def frames(messages: list[dict], *, executor: Executor | None = None) -> list:
    """Run the stdio loop over the messages and return the decoded output lines in order."""

    worker = executor or Executor()
    stdin = io.StringIO("".join(encode(message) + "\n" for message in messages))
    stdout = io.StringIO()
    try:
        serve_stdio(Dispatcher(executor=worker), stdin=stdin, stdout=stdout)
    finally:
        if executor is None:
            worker.close()
    # Requests are answered concurrently, so order the output by request id.
    decoded = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    return sorted(decoded, key=lambda item: item["id"] if isinstance(item, dict) and isinstance(item["id"], int) else 10**9)


def test_initialize_and_discover_over_stdio() -> None:
    (legacy,) = frames([initialize()])
    assert legacy["result"]["protocolVersion"] == "2025-06-18"
    assert legacy["result"]["serverInfo"]["name"] == "notesctl"
    (discover,) = frames([modern("server/discover")])
    assert discover["result"]["supportedVersions"] == [MODERN_VERSION]


def test_tools_list_matches_the_catalog_and_carries_no_linkage_without_apps() -> None:
    _, listed = frames([initialize(), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    tools = listed["result"]["tools"]
    assert [tool["name"] for tool in tools] == list(MCP_TOOL_NAMES)
    search = next(tool for tool in tools if tool["name"] == "notesctl_search")
    assert search["inputSchema"]["properties"]["query"]
    assert search["annotations"]["readOnlyHint"] is True
    assert search["_meta"] == {  # legacy client without Apps: deprecated aliases only
        "ui/resourceUri": UI_RESOURCE_URI,
        "openai/outputTemplate": UI_RESOURCE_URI,
        "openai/widgetAccessible": True,
    }
    (modern_listed,) = frames([modern("tools/list")])
    assert "_meta" not in modern_listed["result"]["tools"][0]


def test_tools_call_returns_structured_content_and_compact_text() -> None:
    _, response = frames([initialize(), call("notesctl_search", {"query": "Welcome", "limit": 5})])
    result = response["result"]
    structured = result["structuredContent"]
    assert structured["tool"] == "notesctl_search" and structured["succeeded"] is True
    assert structured["stdout"] == ""
    assert json.loads(result["content"][0]["text"]) == structured
    assert "\n" not in result["content"][0]["text"]
    assert result["isError"] is False
    assert "ui" not in result["_meta"] and UI_META_KEY in result["_meta"]  # legacy aliases plus hints, no nested linkage
    assert structured["profile"] == "noteRows" and "ui" not in structured
    (modern_call,) = frames([modern("tools/call", {"name": "notesctl_search", "arguments": {"query": "Welcome"}})])
    assert "_meta" not in modern_call["result"] or set(modern_call["result"]["_meta"]) == {"io.modelcontextprotocol/serverInfo"}


def test_apps_client_gets_linkage_hints_and_structured_fallback() -> None:
    _, response = frames([initialize("2025-11-25", APPS_CAPABILITIES), call("notesctl_search", {"query": "Welcome", "limit": 5})])
    result = response["result"]
    meta = result["_meta"]
    assert meta["ui"] == {"resourceUri": UI_RESOURCE_URI, "visibility": ["model", "app"]}
    assert meta["ui/resourceUri"] == UI_RESOURCE_URI
    hints = meta[UI_META_KEY]
    assert hints["toolName"] == "notesctl_search" and hints["profile"] == "noteRows"
    assert [item["id"] for item in hints["actions"]] == ["view_note", "open_in_notes"]
    structured = result["structuredContent"]
    assert structured["profile"] == "noteRows"
    assert structured["ui"]["resourceUri"] == UI_RESOURCE_URI
    _, listed = frames([initialize("2025-11-25", APPS_CAPABILITIES), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    tool_meta = listed["result"]["tools"][0]["_meta"]
    assert tool_meta["ui"]["resourceUri"] == UI_RESOURCE_URI
    assert UI_META_KEY not in tool_meta  # rendering hints travel with results, not descriptors


def test_protocol_errors_and_tool_errors_use_separate_channels() -> None:
    _, unknown_method, missing_argument, unknown_tool, failed_call = frames(
        [
            initialize(),
            {"jsonrpc": "2.0", "id": 2, "method": "nope"},
            call("notesctl_search", {}, request_id=3),
            call("nonexistent", {}, request_id=4),
            call("notesctl_show", {"note_id": "999999"}, request_id=5),
        ]
    )
    assert unknown_method["error"]["code"] == METHOD_NOT_FOUND
    assert missing_argument["error"]["code"] == INVALID_PARAMS
    assert unknown_tool["error"]["code"] == INVALID_PARAMS
    assert "notesctl_search" in unknown_tool["error"]["data"]["availableTools"]
    failed = failed_call["result"]
    assert failed["isError"] is True and failed["structuredContent"]["succeeded"] is False


def test_batches_are_answered_as_one_array_for_early_legacy_clients() -> None:
    stdin = io.StringIO(encode(initialize("2025-03-26")) + "\n" + encode([{"jsonrpc": "2.0", "id": 2, "method": "ping"}, {"jsonrpc": "2.0", "id": 3, "method": "ping"}]) + "\n")
    stdout = io.StringIO()
    executor = Executor()
    try:
        serve_stdio(Dispatcher(executor=executor), stdin=stdin, stdout=stdout)
    finally:
        executor.close()
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [item["id"] for item in lines[1]] == [2, 3]
    _, refused = frames([initialize("2025-06-18"), [{"jsonrpc": "2.0", "id": 2, "method": "ping"}]])
    assert refused["error"]["code"] == -32600


def test_ping_is_answered_while_a_tool_call_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = Executor()
    started = threading.Event()

    def slow(argv, stdin_text):
        started.set()
        time.sleep(0.6)
        return 0, "[]", ""

    monkeypatch.setattr(executor, "_invoke", slow)
    reader, writer = os.pipe()
    stdout = io.StringIO()
    dispatcher = Dispatcher(executor=executor)
    stdin = io.TextIOWrapper(os.fdopen(reader, "rb"), encoding="utf-8")
    thread = threading.Thread(target=serve_stdio, args=(dispatcher,), kwargs={"stdin": stdin, "stdout": stdout})
    thread.start()
    try:
        os.write(writer, (encode(initialize()) + "\n" + encode(call("notesctl_folders", {}, request_id=2)) + "\n").encode())
        assert started.wait(5)
        os.write(writer, (encode({"jsonrpc": "2.0", "id": 3, "method": "ping"}) + "\n").encode())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and stdout.getvalue().count("\n") < 3:
            time.sleep(0.01)
    finally:
        os.close(writer)
        thread.join(5)
        executor.close()
    ids = [json.loads(line)["id"] for line in stdout.getvalue().splitlines()]
    assert ids == [1, 3, 2]


TRASH_CALL = {"note_uuid": "0A1B2C3D-0000-4000-8000-000000000042", "folder_identifier": "Folder-Notes", "revision_before": "rev"}


def _cancel(request_id: int) -> dict:
    return {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": request_id, "reason": "User pressed Stop"}}


def _serve_with_blocked_first_call(monkeypatch: pytest.MonkeyPatch):
    """A stdio server whose commands block until released; finish() closes stdin and returns the answered ids."""

    executor = Executor()
    started = threading.Event()
    release = threading.Event()
    ran: list[list[str]] = []

    def blocked(argv, stdin_text):
        ran.append(argv)
        started.set()
        assert release.wait(5)
        return 0, "[]", ""

    monkeypatch.setattr(executor, "_invoke", blocked)
    reader, writer = os.pipe()
    stdout = io.StringIO()
    stdin = io.TextIOWrapper(os.fdopen(reader, "rb"), encoding="utf-8")
    thread = threading.Thread(target=serve_stdio, args=(Dispatcher(executor=executor),), kwargs={"stdin": stdin, "stdout": stdout})
    thread.start()

    def send(*messages: dict) -> None:
        os.write(writer, "".join(encode(message) + "\n" for message in messages).encode())

    def answered() -> list:
        return [json.loads(line)["id"] for line in stdout.getvalue().splitlines()]

    def wait_for_ids(*ids: int) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not set(ids) <= set(answered()):
            time.sleep(0.01)
        assert set(ids) <= set(answered()), answered()

    def finish() -> list:
        release.set()
        os.close(writer)
        thread.join(5)
        executor.close()
        return answered()

    return send, started, wait_for_ids, release, finish, ran


def test_a_cancelled_tool_call_still_queued_never_runs_and_gets_no_response(monkeypatch: pytest.MonkeyPatch) -> None:
    send, started, wait_for_ids, release, finish, ran = _serve_with_blocked_first_call(monkeypatch)
    try:
        send(initialize(), call("notesctl_folders", {}, request_id=2))
        assert started.wait(5)
        # A write queues behind the slow read; the user presses Stop before it starts.
        send(call("notesctl_trash", TRASH_CALL, request_id=3), _cancel(3), {"jsonrpc": "2.0", "id": 4, "method": "ping"})
        # The ping is read after the cancellation, so once it is answered the cancellation is recorded.
        wait_for_ids(1, 4)
        release.set()
        wait_for_ids(2)
    finally:
        ids = finish()
    assert [argv[0] for argv in ran] == ["folders"]
    assert sorted(ids) == [1, 2, 4]


def test_a_cancelled_tool_call_already_running_finishes_without_a_response(monkeypatch: pytest.MonkeyPatch) -> None:
    send, started, wait_for_ids, release, finish, ran = _serve_with_blocked_first_call(monkeypatch)
    try:
        send(initialize(), call("notesctl_folders", {}, request_id=2))
        assert started.wait(5)
        send(_cancel(2), {"jsonrpc": "2.0", "id": 3, "method": "ping"})
        wait_for_ids(1, 3)
    finally:
        # finish() releases the command and waits for every request to be handled.
        ids = finish()
    assert [argv[0] for argv in ran] == ["folders"]
    assert sorted(ids) == [1, 3]


def test_ping_and_listings_stay_responsive_with_all_rpc_workers_waiting(monkeypatch):
    send, started, wait_for_ids, release, finish, ran = _serve_with_blocked_first_call(monkeypatch)
    try:
        send(initialize(), *(call("notesctl_folders", {}, request_id=i) for i in range(2, 6)))
        assert started.wait(5)
        send({"jsonrpc": "2.0", "id": 6, "method": "ping"},
             {"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        # Neither response may depend on releasing the blocked CLI worker.
        wait_for_ids(6, 7)
    finally:
        ids = finish()
    assert ids.index(6) < ids.index(2)
    assert ids.index(7) < ids.index(2)


def test_overloaded_stdio_refuses_more_work_but_keeps_ping_responsive(monkeypatch):
    monkeypatch.setattr("notesctl.mcp.transport_stdio.MAX_PENDING_REQUESTS", 1)
    send, started, wait_for_ids, release, finish, ran = _serve_with_blocked_first_call(monkeypatch)
    try:
        send(initialize(), call("notesctl_folders", {}, request_id=2))
        assert started.wait(5)
        send(call("notesctl_folders", {}, request_id=3), {"jsonrpc": "2.0", "id": 4, "method": "ping"})
        wait_for_ids(3, 4)
    finally:
        finish()
    assert len(ran) == 1


def test_stdio_recovers_after_an_oversized_or_invalid_frame(monkeypatch):
    monkeypatch.setattr("notesctl.mcp.transport_stdio.MAX_MESSAGE_BYTES", 256)
    messages = 'x' * 1024 + '\n' + encode({"jsonrpc": "2.0", "id": 1, "method": []}) + '\n'
    messages += encode({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + '\n'
    output = io.StringIO()
    executor = Executor()
    try:
        serve_stdio(Dispatcher(executor=executor), stdin=io.StringIO(messages), stdout=output)
    finally:
        executor.close()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert any(reply.get("id") == 2 and reply.get("result") == {} for reply in replies)
    assert len([reply for reply in replies if "error" in reply]) == 2


def test_cancellations_are_remembered_per_id_type_and_bounded() -> None:
    from notesctl.mcp.server import CANCELLED_IDS_KEPT

    executor = Executor()
    try:
        dispatcher = Dispatcher(executor=executor)
        dispatcher.handle(_cancel("7"))
        assert dispatcher.handle({"jsonrpc": "2.0", "id": 7, "method": "ping"}) is not None, "7 and \"7\" are different ids"
        assert dispatcher.handle({"jsonrpc": "2.0", "id": "7", "method": "ping"}) is None
        assert dispatcher.handle({"jsonrpc": "2.0", "id": "7", "method": "ping"}) is not None, "a dropped id is forgotten"
        for request_id in range(CANCELLED_IDS_KEPT + 50):
            dispatcher.handle(_cancel(request_id))
        assert dispatcher.handle({"jsonrpc": "2.0", "id": 0, "method": "ping"}) is not None, "the oldest are forgotten"
        assert dispatcher.handle({"jsonrpc": "2.0", "id": CANCELLED_IDS_KEPT + 49, "method": "ping"}) is None
        shared = Dispatcher(executor=executor, track_cancellations=False)
        shared.handle(_cancel(9))
        assert shared.handle({"jsonrpc": "2.0", "id": 9, "method": "ping"}) is not None
    finally:
        executor.close()


def test_stray_prints_cannot_corrupt_frames() -> None:
    original_stdout = sys.stdout
    saved_fd = os.dup(1)
    read_fd, write_fd = os.pipe()
    try:
        os.dup2(write_fd, 1)
        os.close(write_fd)
        rpc = hijack_stdout()
        print("GARBAGE-PRINT")
        sys.stdout.write("GARBAGE-WRITE\n")
        rpc.write(encode({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}) + "\n")
        rpc.close()
        data = b""
        while chunk := os.read(read_fd, 4096):
            data += chunk
    finally:
        os.dup2(saved_fd, 1)
        os.close(saved_fd)
        sys.stdout = original_stdout
        os.close(read_fd)
    assert b"GARBAGE" not in data
    assert json.loads(data)["result"]["ok"] is True


def test_mcp_probe_reports_version_tool_count_and_timing(capsys: pytest.CaptureFixture[str]) -> None:
    from notesctl.cli import main

    assert main(["mcp", "probe", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["protocolVersion"] == "2025-11-25"
    assert payload["toolCount"] == len(MCP_TOOL_NAMES)
    assert payload["timing"]["sampleTool"] == "notesctl_folders"
    assert "initializeSeconds" in payload["timing"]


def test_http_serve_forwards_isolate(monkeypatch):
    from notesctl.cli import main
    from notesctl.mcp import http_transport

    config = {"token": "test-token"}
    calls = []
    monkeypatch.setattr(http_transport, "load_http_config", lambda: config)
    monkeypatch.setattr(http_transport, "serve_http", lambda value, **options: calls.append((value, options)) or 0)
    assert main(["mcp", "serve", "--http", "--isolate"]) == 0
    assert calls == [(config, {"isolate": True})]


def _checklist_store(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-show")
    folder = builder.add_folder("Notes", account, identifier="Folder-Notes")
    runs = [build_attribute_run(5, style_type=103, checklist_done=True), build_attribute_run(4, style_type=103, checklist_done=False)]
    body = gzip.compress(build_note_store_proto("Done\nTodo", runs))
    note_uuid = "0A1B2C3D-0000-4000-8000-000000000042"
    note_id = builder.add_note("Tasks", folder, account, body=body, has_checklist=1, identifier=note_uuid)
    builder.commit()
    builder.close()
    return db, note_id, note_uuid


def test_show_returns_checkable_checklist_rows(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, note_id, note_uuid = _checklist_store(tmp_path)
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(db))
    _, by_uuid, by_id = frames(
        [
            initialize("2025-11-25", APPS_CAPABILITIES),
            call("notesctl_show", {"note_id": note_uuid}, request_id=2),
            call("notesctl_show", {"note_id": str(note_id)}, request_id=3),
        ]
    )
    for response in (by_uuid, by_id):
        note = response["result"]["structuredContent"]["result"]
        assert note["identifier"] == note_uuid and note["folderIdentifier"] == "Folder-Notes"
        assert "Todo" in note["markdown"]
        rows = checklist_rows(note)
        assert [row["checked"] for row in rows] == [True, False]
        assert [row["index"] for row in rows] == [0, 1]
        unchecked = rows[1]
        arguments = {
            key: unchecked[value.strip("{}")] if isinstance(value, str) and value.startswith("{") else value
            for key, value in TOOLS_BY_NAME["notesctl_show"].actions[2]["arguments"].items()
        }
        assert validate_arguments(TOOLS_BY_NAME["notesctl_check"].input_schema, arguments) == {
            "note_uuid": note_uuid,
            "folder_identifier": "Folder-Notes",
            "index": 1,
            "expected_text": "Todo",
        }


def test_show_stamps_checklist_indexes_that_count_empty_items_like_notes(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # notesctl check --index numbers every checklist paragraph, empty ones included
    # (the empty paragraph's styled newline makes it a checklist item), so "Call mom"
    # after an empty checkbox is index 2.
    db = tmp_path / "Checklist.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-x")
    folder = builder.add_folder("Notes", account, identifier="Folder-Notes")
    runs = [
        build_attribute_run(10, style_type=0),
        build_attribute_run(9, style_type=103, checklist_done=False),
        build_attribute_run(1, style_type=103, checklist_done=False),
        build_attribute_run(9, style_type=103, checklist_done=False),
        build_attribute_run(8, style_type=103, checklist_done=False),
    ]
    body = gzip.compress(build_note_store_proto("Groceries\nBuy milk\n\nCall mom\nPay rent", runs))
    note_uuid = "0A1B2C3D-0000-4000-8000-000000000042"
    builder.add_note("Groceries", folder, account, body=body, has_checklist=1, identifier=note_uuid)
    builder.commit()
    builder.close()
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(db))
    _, shown = frames([initialize("2025-11-25", APPS_CAPABILITIES), call("notesctl_show", {"note_id": note_uuid})])
    rows = checklist_rows(shown["result"]["structuredContent"]["result"])
    assert [(row["text"], row.get("index")) for row in rows] == [("Buy milk", 0), ("", None), ("Call mom", 2), ("Pay rent", 3)]
    check = next(action for action in TOOLS_BY_NAME["notesctl_show"].actions if action["id"] == "check_item")
    assert [all(field in row for field in check["requiredRowFields"]) for row in rows] == [True, False, True, True]


def test_verbose_trace_names_each_request_and_the_stdin_close(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from notesctl.mcp import server as server_module

    monkeypatch.setattr(server_module, "_verbose", True)
    stdin = io.StringIO(encode({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\nnot json\n" + encode(call("notesctl_folders", {}, request_id=2)) + "\n")
    stdout = io.StringIO()
    executor = Executor()
    try:
        assert serve_stdio(Dispatcher(executor=executor), stdin=stdin, stdout=stdout) == 0
    finally:
        executor.close()
    trace = capsys.readouterr().err
    assert "[notesctl mcp] request 1 ping" in trace
    assert "[notesctl mcp] done 1 ping: ok in " in trace
    assert "[notesctl mcp] parse error: 'not json'" in trace
    assert "[notesctl mcp] done 2 tools/call notesctl_folders:" in trace
    assert trace.rstrip().endswith("[notesctl mcp] stdin closed; server exiting")
    assert "[notesctl mcp]" not in stdout.getvalue()


def test_trace_lines_reach_the_log_not_a_running_tools_stderr(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import notesctl.cli
    from notesctl.mcp import server as server_module

    monkeypatch.setattr(server_module, "_verbose", True)
    started, release = threading.Event(), threading.Event()

    def slow_cli(argv):
        started.set()
        assert release.wait(5)
        print("[]")
        return 0

    monkeypatch.setattr(notesctl.cli, "main", slow_cli)
    executor = Executor()
    reader, writer = os.pipe()
    stdout = io.StringIO()
    stdin = io.TextIOWrapper(os.fdopen(reader, "rb"), encoding="utf-8")
    thread = threading.Thread(target=serve_stdio, args=(Dispatcher(executor=executor),), kwargs={"stdin": stdin, "stdout": stdout})
    thread.start()
    try:
        os.write(writer, (encode(call("notesctl_folders", {}, request_id=2)) + "\n").encode())
        assert started.wait(5)
        # The in-process CLI has redirected sys.stderr; the ping's trace must not follow it.
        os.write(writer, (encode({"jsonrpc": "2.0", "id": 3, "method": "ping"}) + "\n").encode())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and '"id":3' not in stdout.getvalue():
            time.sleep(0.01)
        release.set()
    finally:
        release.set()
        os.close(writer)
        thread.join(5)
        executor.close()
    tool = next(json.loads(line) for line in stdout.getvalue().splitlines() if json.loads(line)["id"] == 2)
    assert tool["result"]["structuredContent"]["stderr"] == ""
    assert "[notesctl mcp] done 3 ping: ok" in capsys.readouterr().err


def test_serve_in_a_terminal_prints_a_banner_and_traces(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from notesctl.mcp import cli as mcp_cli
    from notesctl.mcp import server as server_module
    from notesctl.mcp import transport_stdio

    monkeypatch.setattr(server_module, "_verbose", False)
    monkeypatch.setattr(mcp_cli, "_stderr_is_terminal", lambda: True)
    monkeypatch.setattr(mcp_cli, "_stdin_is_terminal", lambda: True)
    monkeypatch.setattr(transport_stdio, "hijack_stdout", lambda: io.StringIO())
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(encode({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode() + b"\n"), encoding="utf-8"))
    args = type("Args", (), {"client": "demo"})()
    assert mcp_cli.run_serve(args) == 0
    err = capsys.readouterr().err
    assert err.startswith("notesctl ")
    assert "MCP server (stdio), client demo" in err
    assert "Waiting for an MCP client on standard input" in err
    assert "notesctl mcp probe" in err
    assert '{"jsonrpc":"2.0","id":1,"method":"ping"}' in err
    assert "[notesctl mcp] done 1 ping: ok" in err
    assert err.rstrip().endswith("client closed standard input.")
    assert server_module.verbose() is True


def test_serve_without_a_terminal_stays_silent(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from notesctl.mcp import cli as mcp_cli
    from notesctl.mcp import server as server_module
    from notesctl.mcp import transport_stdio

    monkeypatch.setattr(server_module, "_verbose", False)
    monkeypatch.setattr(mcp_cli, "_stderr_is_terminal", lambda: False)
    monkeypatch.setattr(transport_stdio, "hijack_stdout", lambda: io.StringIO())
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(encode({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode() + b"\n"), encoding="utf-8"))
    assert mcp_cli.run_serve(type("Args", (), {})()) == 0
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b""), encoding="utf-8"))
    assert mcp_cli.run_serve(type("Args", (), {"verbose": True})()) == 0
    assert capsys.readouterr().err.strip() == "[notesctl mcp] stdin closed; server exiting"
