"""The loopback Streamable HTTP endpoint: auth, origin, headers, sessions, and error mapping."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time

import pytest

from notesctl.mcp import APPS_EXTENSION, APPS_MIME_TYPE
from notesctl.mcp.executor import Executor
from notesctl.mcp.http_transport import HTTP_MAX_BODY, LOOPBACK_HOSTS, MCPHTTPServer, host_of
from notesctl.mcp.jsonrpc import HEADER_MISMATCH, METHOD_NOT_FOUND, PARSE_ERROR, UNSUPPORTED_PROTOCOL_VERSION
from notesctl.mcp.protocol import CLIENT_CAPABILITIES_META, MODERN_VERSION, PROTOCOL_VERSION_META

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MODERN = {**AUTH, "MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "tools/list"}
META = {PROTOCOL_VERSION_META: MODERN_VERSION, CLIENT_CAPABILITIES_META: {}}


@pytest.fixture(scope="module")
def endpoint():
    executor = Executor()
    httpd = MCPHTTPServer(("127.0.0.1", 0), token=TOKEN, allowed_hosts=LOOPBACK_HOSTS | {"mac.example.ts.net"}, executor=executor)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        executor.close()


def call(port: int, method: str = "POST", path: str = "/notesctl", body=None, headers: dict | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    request_headers = {"Content-Type": "application/json", **(headers or {})}
    connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=request_headers)
    response = connection.getresponse()
    data = response.read().decode("utf-8")
    connection.close()
    return response.status, {key.lower(): value for key, value in response.getheaders()}, json.loads(data) if data else None


def test_health_needs_no_token_and_works_under_the_mount_path(endpoint: int) -> None:
    for path in ("/health", "/notesctl/health", "/"):
        status, _, payload = call(endpoint, "GET", path)
        assert status == 200 and payload["ok"] is True and payload["name"] == "notesctl"
        assert MODERN_VERSION in payload["protocolVersions"]


def test_token_origin_and_host_are_enforced(endpoint: int) -> None:
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    status, headers, _ = call(endpoint, body=ping)
    assert status == 401 and "bearer" in headers["www-authenticate"].lower()
    assert call(endpoint, body=ping, headers={"Authorization": "Bearer nope"})[0] == 401
    assert call(endpoint, body=ping, headers={**AUTH, "Origin": "https://evil.example"})[0] == 403
    assert call(endpoint, body=ping, headers={**AUTH, "Origin": "https://mac.example.ts.net"})[0] == 200
    assert call(endpoint, body=ping, headers={**AUTH, "Host": "evil.example"})[0] == 403
    assert call(endpoint, body=ping, headers={**AUTH, "Host": "mac.example.ts.net"})[0] == 200
    assert host_of("https://Mac.Example.ts.net:443/x") == "mac.example.ts.net"
    assert host_of("127.0.0.1:7363") == "127.0.0.1"
    assert host_of("[::1]:7363") == "::1"


def test_modern_requests_validate_the_mirrored_headers(endpoint: int) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}}
    status, headers, payload = call(endpoint, body=body, headers=MODERN)
    assert status == 200 and headers["mcp-protocol-version"] == MODERN_VERSION
    assert payload["result"]["resultType"] == "complete" and payload["result"]["ttlMs"] > 0
    for broken, fragment in (
        ({**MODERN, "MCP-Protocol-Version": None}, "MCP-Protocol-Version"),
        ({**MODERN, "Mcp-Method": "ping"}, "Mcp-Method"),
        ({**MODERN, "Mcp-Method": None}, "Mcp-Method"),
    ):
        status, _, payload = call(endpoint, body=body, headers={k: v for k, v in broken.items() if v is not None})
        assert status == 400 and payload["error"]["code"] == HEADER_MISMATCH and fragment in payload["error"]["message"]
    tool_call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"_meta": META, "name": "notesctl_folders", "arguments": {}}}
    status, _, payload = call(endpoint, body=tool_call, headers={**MODERN, "Mcp-Method": "tools/call", "Mcp-Name": "notesctl_folders"})
    assert status == 200 and payload["result"]["structuredContent"]["succeeded"] is True
    status, _, payload = call(endpoint, body=tool_call, headers={**MODERN, "Mcp-Method": "tools/call", "Mcp-Name": "notesctl_tags"})
    assert status == 400 and payload["error"]["code"] == HEADER_MISMATCH
    encoded = "=?base64?" + __import__("base64").b64encode(b"notesctl_folders").decode() + "?="
    assert call(endpoint, body=tool_call, headers={**MODERN, "Mcp-Method": "tools/call", "Mcp-Name": encoded})[0] == 200

    missing_meta = {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
    status, _, payload = call(endpoint, body=missing_meta, headers=MODERN)
    assert status == 400 and payload["error"]["code"] == HEADER_MISMATCH


def test_modern_errors_map_to_http_status(endpoint: int) -> None:
    wrong = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": {PROTOCOL_VERSION_META: "2025-11-25", CLIENT_CAPABILITIES_META: {}}}}
    status, _, payload = call(endpoint, body=wrong, headers={**MODERN, "MCP-Protocol-Version": "2025-11-25"})
    assert status == 400 and payload["error"]["code"] == UNSUPPORTED_PROTOCOL_VERSION
    unknown = {"jsonrpc": "2.0", "id": 1, "method": "nope", "params": {"_meta": META}}
    status, _, payload = call(endpoint, body=unknown, headers={**MODERN, "Mcp-Method": "nope"})
    assert status == 404 and payload["error"]["code"] == METHOD_NOT_FOUND
    notification = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"_meta": META, "requestId": 1}}
    status, _, payload = call(endpoint, body=notification, headers={**MODERN, "Mcp-Method": "notifications/cancelled"})
    assert status == 202 and payload is None
    discover = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": META}}
    status, _, payload = call(endpoint, body=discover, headers={**MODERN, "Mcp-Method": "server/discover"})
    assert status == 200 and payload["result"]["supportedVersions"] == [MODERN_VERSION]


def test_skills_need_no_name_header_but_a_skill_read_does(endpoint: int) -> None:
    for request_id, method, params in ((1, "skills/list", {}), (2, "skills/get", {"uri": "skill://notes/SKILL.md"})):
        body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {**params, "_meta": META}}
        status, _, payload = call(endpoint, body=body, headers={**MODERN, "Mcp-Method": method})
        assert status == 200 and payload["result"]["cacheScope"] == "public", payload
    for uri, expected_status in (("skill://notes/SKILL.md", 200), ("skill://nope/SKILL.md", 400)):
        read = {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"_meta": META, "uri": uri}}
        headers = {**MODERN, "Mcp-Method": "resources/read"}
        assert call(endpoint, body=read, headers=headers)[2]["error"]["code"] == HEADER_MISMATCH
        status, _, payload = call(endpoint, body=read, headers={**headers, "Mcp-Name": uri})
        assert status == expected_status, payload


def test_legacy_sessions_are_minted_remembered_and_deletable(endpoint: int) -> None:
    apps = {"extensions": {APPS_EXTENSION: {"mimeTypes": [APPS_MIME_TYPE]}}}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": apps, "clientInfo": {"name": "t", "version": "1"}}}
    status, headers, payload = call(endpoint, body=init, headers=AUTH)
    assert status == 200 and payload["result"]["protocolVersion"] == "2025-06-18"
    session = headers["mcp-session-id"]
    assert session and headers["mcp-protocol-version"] == "2025-06-18"
    status, _, _ = call(endpoint, body={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers={**AUTH, "Mcp-Session-Id": session})
    assert status == 202
    status, _, payload = call(endpoint, body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers={**AUTH, "Mcp-Session-Id": session, "MCP-Protocol-Version": "2025-06-18"})
    assert status == 200 and "resultType" not in payload["result"]
    assert "ui" in payload["result"]["tools"][0]["_meta"], "the session remembers the negotiated Apps capability"
    status, _, _ = call(endpoint, body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers={**AUTH, "Mcp-Session-Id": "unknown"})
    assert status == 404
    status, _, payload = call(endpoint, body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=AUTH)
    assert status == 200 and "ui" not in payload["result"]["tools"][0]["_meta"], "a session-less legacy request is still served"
    status, _, payload = call(endpoint, body={"jsonrpc": "2.0", "id": 2, "method": "ping"}, headers={**AUTH, "MCP-Protocol-Version": "1999-01-01"})
    assert status == 400 and payload["error"]["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert call(endpoint, "GET", headers=AUTH)[0] == 405
    assert call(endpoint, "DELETE", headers={**AUTH, "Mcp-Session-Id": session})[0] == 200
    assert call(endpoint, "DELETE", headers={**AUTH, "Mcp-Session-Id": session})[0] == 404
    assert call(endpoint, "DELETE", headers=AUTH)[0] == 405


def test_batches_follow_the_negotiated_version(endpoint: int) -> None:
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    _, headers, _ = call(endpoint, body=init, headers=AUTH)
    session = headers["mcp-session-id"]
    batch = [{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 2, "method": "ping"}]
    status, _, payload = call(endpoint, body=batch, headers={**AUTH, "Mcp-Session-Id": session})
    assert status == 200 and [item["id"] for item in payload] == [1, 2]
    status, _, payload = call(endpoint, body=batch, headers=AUTH)
    assert status == 400 and payload["error"]["code"] == -32600
    status, _, payload = call(endpoint, body=[], headers={**AUTH, "Mcp-Session-Id": session})
    assert status == 400 and payload["error"]["code"] == -32600
    # An initialize inside a batch starts its own session, like a lone one, and leaves
    # the dispatcher every session-less client shares untouched.
    old_init = {**init, "params": {**init["params"], "protocolVersion": "2024-11-05"}}
    status, headers, payload = call(endpoint, body=[old_init, {"jsonrpc": "2.0", "id": 2, "method": "ping"}], headers=AUTH)
    assert status == 200 and headers["mcp-session-id"] and len(payload) == 2
    status, _, payload = call(endpoint, body=batch, headers=AUTH)
    assert status == 400 and payload["error"]["code"] == -32600
    # A batch whose initialize asks for a revision without batches is refused before
    # any session exists, and it leaves the live session it named as it was.
    new_init = {**init, "params": {**init["params"], "protocolVersion": "2025-06-18"}}
    refused = [new_init, {"jsonrpc": "2.0", "id": 2, "method": "ping"}]
    status, headers, payload = call(endpoint, body=refused, headers=AUTH)
    assert status == 400 and payload["error"]["code"] == -32600 and "mcp-session-id" not in headers
    assert call(endpoint, body=refused, headers={**AUTH, "Mcp-Session-Id": session})[0] == 400
    # One initialize that allows batches does not excuse a second that does not.
    mixed = [init, new_init, {"jsonrpc": "2.0", "id": 2, "method": "ping"}]
    status, headers, _ = call(endpoint, body=mixed, headers=AUTH)
    assert status == 400 and "mcp-session-id" not in headers
    assert call(endpoint, body=mixed, headers={**AUTH, "Mcp-Session-Id": session})[0] == 400
    status, _, payload = call(endpoint, body=batch, headers={**AUTH, "Mcp-Session-Id": session})
    assert status == 200 and [item["id"] for item in payload] == [1, 2]


def test_rejected_request_does_not_poison_a_keep_alive_connection(endpoint: int) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=30)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    connection.request("POST", "/notesctl", body=body, headers={"Content-Type": "application/json"})
    first = connection.getresponse()
    first.read()
    assert first.status == 401
    connection.request("POST", "/notesctl", body=body, headers={**AUTH, "Content-Type": "application/json"})
    second = connection.getresponse()
    payload = json.loads(second.read().decode("utf-8"))
    connection.close()
    assert second.status == 200 and payload["result"] == {}


def test_parse_errors_and_oversized_bodies(endpoint: int) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=30)
    connection.request("POST", "/notesctl", body="{not json", headers={**AUTH, "Content-Type": "application/json"})
    response = connection.getresponse()
    payload = json.loads(response.read().decode("utf-8"))
    connection.close()
    assert response.status == 400 and payload["error"]["code"] == PARSE_ERROR
    connection = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=30)
    connection.putrequest("POST", "/notesctl")
    connection.putheader("Content-Length", str(HTTP_MAX_BODY + 1))
    connection.endheaders()
    response = connection.getresponse()
    assert response.status == 413
    connection.close()


def test_hostile_authorization_and_content_length_get_clean_responses(endpoint: int) -> None:
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    # A non-ASCII credential must be a 401, not a crashed handler with no response.
    assert call(endpoint, body=ping, headers={"Authorization": "Bearer éx"})[0] == 401
    connection = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=5)
    connection.putrequest("POST", "/notesctl")
    connection.putheader("Content-Length", "-1")
    connection.endheaders()
    response = connection.getresponse()
    assert response.status == 400
    connection.close()
    # The health path is matched as a path segment, not as a suffix.
    assert call(endpoint, "GET", "/unhealth")[0] == 401


@pytest.mark.parametrize("origin", ["null", "https://[", "file://localhost", "https://localhost/path", "https://user@localhost"])
def test_invalid_origins_are_refused_even_with_a_valid_token(endpoint, origin):
    assert call(endpoint, body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={**AUTH, "Origin": origin})[0] == 403
    assert call(endpoint, "GET", "/health", headers={"Origin": origin})[0] == 403


def test_unauthorized_request_is_rejected_before_waiting_for_its_body(endpoint):
    connection = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=2)
    try:
        connection.putrequest("POST", "/notesctl")
        connection.putheader("Content-Length", "1000")
        connection.endheaders()  # no body: authentication must not wait for it
        response = connection.getresponse()
        assert response.status == 401
        assert response.getheader("Connection") == "close"
        response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("headers", [[("Content-Length", "2"), ("Content-Length", "3")], [("Transfer-Encoding", "chunked")]])
def test_ambiguous_http_framing_is_rejected(endpoint, headers):
    connection = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=2)
    try:
        connection.putrequest("POST", "/notesctl")
        connection.putheader("Authorization", AUTH["Authorization"])
        for key, value in headers:
            connection.putheader(key, value)
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 400
        assert response.getheader("Connection") == "close"
        response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("raw", ["[" * 1100 + "0" + "]" * 1100, '{"jsonrpc":"2.0","id":NaN,"method":"ping"}'], ids=["deep", "nan"])
def test_bad_json_is_a_clean_http_error(endpoint, raw):
    connection = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=2)
    try:
        connection.request("POST", "/notesctl", body=raw, headers=AUTH)
        response = connection.getresponse()
        assert response.status == 400
        assert json.loads(response.read())["error"]["code"] == PARSE_ERROR
    finally:
        connection.close()


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_http_worker_limit_and_deadline_release_stalled_clients(phase):
    executor = Executor()
    httpd = MCPHTTPServer(("127.0.0.1", 0), token=TOKEN, executor=executor, max_workers=1, request_io_deadline=0.4)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    stalled = socket.create_connection(("127.0.0.1", port), timeout=2)
    try:
        request = b"POST /notesctl HTTP/1.1\r\nHost: localhost\r\n"
        if phase == "body":
            request += f"Authorization: Bearer {TOKEN}\r\nContent-Length: 100\r\n\r\n{{".encode()
        stalled.sendall(request)
        # The one slot remains occupied until the incomplete request expires.
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and httpd._worker_slots.acquire(blocking=False):
            httpd._worker_slots.release()
            time.sleep(0.005)
        assert call(port, "GET", "/health")[0] == 503
        assert stalled.recv(1) == b""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if call(port, "GET", "/health")[0] == 200:
                break
            time.sleep(0.01)
        else:
            pytest.fail("the expired request did not release its worker")
    finally:
        stalled.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(2)
        executor.close()


def test_endpoint_refuses_non_loopback_binding():
    with pytest.raises(ValueError, match="127.0.0.1"):
        MCPHTTPServer(("0.0.0.0", 0), token=TOKEN)


def test_legacy_sessions_are_reused_on_reinitialize_and_capped(endpoint: int) -> None:
    from notesctl.mcp import http_transport

    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    status, headers, _ = call(endpoint, body=init, headers=AUTH)
    assert status == 200
    session_id = headers["mcp-session-id"]
    status, headers, _ = call(endpoint, body=init, headers={**AUTH, "Mcp-Session-Id": session_id})
    assert status == 200 and headers["mcp-session-id"] == session_id
    ids = [session_id]
    for _ in range(http_transport.HTTP_MAX_SESSIONS + 2):
        ids.append(call(endpoint, body=init, headers=AUTH)[1]["mcp-session-id"])
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    assert call(endpoint, body=ping, headers={**AUTH, "Mcp-Session-Id": ids[-1]})[0] == 200
    assert call(endpoint, body=ping, headers={**AUTH, "Mcp-Session-Id": ids[0]})[0] == 404


def test_a_session_cancellation_stops_a_queued_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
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
    httpd = MCPHTTPServer(("127.0.0.1", 0), token=TOKEN, executor=executor)
    server = threading.Thread(target=httpd.serve_forever, daemon=True)
    server.start()
    port = httpd.server_address[1]
    replies: dict[int, tuple] = {}
    try:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
        session = {**AUTH, "Mcp-Session-Id": call(port, body=init, headers=AUTH)[1]["mcp-session-id"]}

        def post(request_id: int, name: str, arguments: dict) -> None:
            body = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            replies[request_id] = call(port, body=body, headers=session)

        slow = threading.Thread(target=post, args=(2, "notesctl_folders", {}))
        slow.start()
        assert started.wait(5)
        trash = {"note_uuid": "0A1B2C3D-0000-4000-8000-000000000042", "folder_identifier": "Folder-Notes", "revision_before": "rev"}
        queued = threading.Thread(target=post, args=(3, "notesctl_trash", trash))
        queued.start()
        cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 3}}
        assert call(port, body=cancel, headers=session)[0] == 202
        # A cancellation without a session names no client's request: sessionless dispatchers are shared.
        assert call(port, body={"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}}, headers=AUTH)[0] == 202
        assert call(port, body={"jsonrpc": "2.0", "id": 5, "method": "ping"}, headers=AUTH)[0] == 200
        release.set()
        slow.join(10)
        queued.join(10)
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        executor.close()
    assert [argv[0] for argv in ran] == ["folders"]
    assert replies[2][0] == 200 and replies[2][2]["result"]["structuredContent"]["succeeded"] is True
    assert replies[3][0] == 202 and replies[3][2] is None
