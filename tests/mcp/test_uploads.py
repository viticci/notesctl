"""File arguments: the Files extension's inline and uploaded forms, through the dispatcher and the HTTP endpoint."""

from __future__ import annotations

import base64
import hashlib
import http.client
import os
import socket
import threading
import time
from pathlib import Path

import pytest

from notesctl.mcp import FILES_EXTENSION, uploads
from notesctl.mcp.attachments import MAX_ATTACHMENT_BYTES, MAX_UPLOAD_BYTES
from notesctl.mcp.executor import Executor
from notesctl.mcp.http_transport import MCPHTTPServer
from notesctl.mcp.jsonrpc import INVALID_PARAMS, MISSING_CLIENT_CAPABILITY, encode, parse_line
from notesctl.mcp.protocol import MODERN_VERSION
from notesctl.mcp.server import Dispatcher
from tests.mcp.test_http_transport import AUTH, TOKEN, call
from tests.mcp.test_protocol_eras import initialize, modern

INLINE = {"extensions": {FILES_EXTENSION: {}}}
UPLOAD = {"extensions": {FILES_EXTENSION: {"upload": {}, "download": {}}}}
RAW = b"%PDF a scan"


def file_input(raw: bytes = RAW, **fields) -> dict:
    return {"id": "file-1", "name": "scan.pdf", "mimeType": "application/pdf", "size": len(raw), **fields}


def inline(raw: bytes = RAW, **fields) -> dict:
    return file_input(raw, data=base64.b64encode(raw).decode(), **fields)


def digest(raw: bytes) -> dict:
    return {"algorithm": "sha-256", "value": base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")}


def attach(**arguments) -> dict:
    return {"name": "notesctl_create_with_attachment", "arguments": {"title": "Scan", **arguments}}


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch):
    """An executor that records the file each command would attach, and runs nothing."""

    executor = Executor()
    executor.attached = []

    def record(argv, stdin_text):
        path = argv[argv.index("--file") + 1]
        name = next(item for item in argv if item.startswith("--filename=")).removeprefix("--filename=")
        executor.attached.append((name, Path(path).read_bytes()))
        return 0, '{"status":"ok"}', ""

    monkeypatch.setattr(executor, "_invoke", record)
    yield executor
    executor.close()


def test_file_is_offered_only_to_clients_that_declare_the_extension(executor) -> None:
    dispatcher = Dispatcher(executor=executor)

    def sources(request: dict) -> set:
        listed = {tool["name"]: tool for tool in dispatcher.handle(request)["result"]["tools"]}
        return {"mac_path", "data_base64", "file"} & set(listed["notesctl_attach_file"]["inputSchema"]["properties"])

    assert sources(modern("tools/list", capabilities={})) == {"mac_path", "data_base64"}
    assert sources(modern("tools/list", capabilities=INLINE)) == {"mac_path", "file"}
    # A revision this server does not know is a different, incompatible draft.
    assert sources(modern("tools/list", capabilities={"extensions": {FILES_EXTENSION: {"revision": "9"}}})) == {"mac_path", "data_base64"}
    dispatcher.handle(initialize("2025-11-25"))
    assert sources({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) == {"mac_path", "data_base64"}


def test_inline_files_are_checked_and_attached_whatever_was_declared(executor) -> None:
    dispatcher = Dispatcher(executor=executor)

    def send(arguments: dict, capabilities: dict = {}) -> dict:  # noqa: B006 - never changed
        return dispatcher.handle(modern("tools/call", attach(**arguments), capabilities=capabilities))

    assert send({"file": inline(digest=digest(RAW))})["result"]["isError"] is False
    assert send({"file": inline(name="../../etc/plan.txt")}, INLINE)["result"]["isError"] is False
    assert send({"file": inline(name=""), "filename": "named.pdf"}, INLINE)["result"]["isError"] is False
    assert executor.attached == [("scan.pdf", RAW), ("plan.txt", RAW), ("named.pdf", RAW)]

    for bad in (
        inline(size=3), inline(digest=digest(b"other")), file_input(data="not base64!"), file_input(data=None),
        file_input(b""), inline(name=""), file_input(size=MAX_ATTACHMENT_BYTES + 1), inline(b"x" * (MAX_UPLOAD_BYTES + 1)),
        file_input(),  # no bytes, and this transport has nowhere to upload them
    ):
        result = send({"file": bad}, UPLOAD)["result"]
        assert result["isError"] is True and result["structuredContent"]["stderr"], bad.keys()
    for malformed in ({"id": "x"}, inline(id=""), inline(size="11"), inline(extra=1), inline(digest="abc")):
        assert send({"file": malformed})["error"]["code"] == INVALID_PARAMS
    assert send({"file": inline(), "mac_path": "/tmp/x"})["error"]["code"] == INVALID_PARAMS
    assert len(executor.attached) == 3


def test_the_advertised_inline_limit_fits_in_one_request() -> None:
    # Both inline forms promise 3 MiB; the message limit has to leave room for the base64 and the rest of the call.
    for source in ({"file": inline(b"x" * MAX_UPLOAD_BYTES)}, {"data_base64": base64.b64encode(b"x" * MAX_UPLOAD_BYTES).decode()}):
        parse_line(encode(modern("tools/call", attach(**source), capabilities=INLINE)))


# ── Over the HTTP endpoint ───────────────────────────────────────────────────


@pytest.fixture
def endpoint(executor):
    httpd = MCPHTTPServer(("127.0.0.1", 0), token=TOKEN, executor=executor)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def send(httpd: MCPHTTPServer, params: dict, capabilities: dict = UPLOAD) -> tuple[int, dict]:
    headers = {**AUTH, "MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "tools/call", "Mcp-Name": params["name"]}
    status, _, payload = call(httpd.server_address[1], body=modern("tools/call", params, capabilities=capabilities), headers=headers)
    return status, payload


def put(httpd: MCPHTTPServer, path: str, raw: bytes, headers: dict = AUTH, sent: int | None = None) -> int:
    """PUT ``raw``, or only its first ``sent`` bytes: a refusal comes before the server reads the body."""

    connection = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    connection.putrequest("PUT", path)
    for key, value in {**headers, "Content-Length": str(len(raw))}.items():
        connection.putheader(key, value)
    connection.endheaders()
    connection.send(raw[:sent])
    if sent:
        connection.sock.shutdown(socket.SHUT_WR)
    status = connection.getresponse().status
    connection.close()
    return status


def request_upload(httpd: MCPHTTPServer, params: dict) -> tuple[str, str]:
    """The upload address, as a client under Tailscale's /notesctl mount resolves it, and the requestState."""

    status, payload = send(httpd, params)
    result = payload["result"]
    assert status == 200 and result["resultType"] == "input_required" and "inputRequests" not in result
    [target] = result["_meta"][FILES_EXTENSION]["uploads"]
    assert target["fileId"] == "file-1" and target["credentials"] == "include" and "url" not in target
    return "/notesctl" + target["path"], result["requestState"]


def test_an_uploaded_file_is_attached_once(endpoint, executor) -> None:
    raw = os.urandom(5 * 1024 * 1024)  # more than a call could carry inline
    params = attach(file=file_input(raw, digest=digest(raw)))
    address, state = request_upload(endpoint, params)
    early = send(endpoint, {**params, "requestState": state})[1]["result"]
    assert early["isError"] is True and "have not arrived" in early["structuredContent"]["stderr"]

    assert put(endpoint, address, raw, headers={}, sent=0) == 401
    assert put(endpoint, address, raw[:-1], sent=0) == 400
    assert put(endpoint, address, raw, sent=100) == 400  # dropped part way; the client may try again
    assert put(endpoint, address, raw) == 201
    assert put(endpoint, address, raw, sent=0) == 409
    assert put(endpoint, "/uploads/" + "x" * 32, raw, sent=0) == 404
    assert executor.attached == []

    [pending] = endpoint.uploads._pending.values()
    assert os.fstat(pending.file.fileno()).st_nlink == 0  # no name on disk, so a killed server leaves nothing
    for other in (attach(title="Other", file=params["arguments"]["file"]), {"name": "notesctl_folders", "arguments": {}}):
        status, payload = send(endpoint, {**other, "requestState": state})
        assert status == 400 and payload["error"]["code"] == INVALID_PARAMS
    # Two copies of the same retry at once: the note must get one attachment.
    answers: list[dict] = []
    retries = [threading.Thread(target=lambda: answers.append(send(endpoint, {**params, "requestState": state})[1])) for _ in range(2)]
    for thread in retries:
        thread.start()
    for thread in retries:
        thread.join()
    assert sorted("error" in answer for answer in answers) == [False, True]
    assert executor.attached == [("scan.pdf", raw)]
    assert pending.file.closed
    assert send(endpoint, {**params, "requestState": state})[1]["error"]["code"] == INVALID_PARAMS


def test_uploads_need_the_declaration_and_matching_bytes(endpoint, executor, monkeypatch: pytest.MonkeyPatch) -> None:
    params = attach(file=file_input(digest=digest(RAW)))
    status, payload = send(endpoint, params, INLINE)
    assert status == 400 and payload["error"]["code"] == MISSING_CLIENT_CAPABILITY
    assert payload["error"]["data"] == {"requiredCapabilities": {"extensions": {FILES_EXTENSION: {"upload": {}}}}}

    address, state = request_upload(endpoint, params)
    assert put(endpoint, address, b"x" * len(RAW)) == 201
    tampered = send(endpoint, {**params, "requestState": state})[1]["result"]
    assert tampered["isError"] is True and "digest" in tampered["structuredContent"]["stderr"]

    monkeypatch.setattr(uploads, "MAX_PENDING", 1)
    assert send(endpoint, params)[1]["result"]["isError"] is True
    assert executor.attached == []


def test_unused_uploads_are_deleted_when_their_state_expires(endpoint, executor, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(uploads, "STATE_WINDOW", 1)
    params = attach(file=file_input())
    address, state = request_upload(endpoint, params)
    assert put(endpoint, address, RAW) == 201
    [pending] = endpoint.uploads._pending.values()
    deadline = time.monotonic() + 5
    while not pending.file.closed and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pending.file.closed
    assert send(endpoint, {**params, "requestState": state})[1]["error"]["code"] == INVALID_PARAMS


def test_task_requests_repeat_the_task_id_in_the_name_header(endpoint) -> None:
    from notesctl.mcp import TASKS_EXTENSION
    from notesctl.mcp.jsonrpc import HEADER_MISMATCH

    body = modern("tasks/get", {"taskId": "t1"}, capabilities={"extensions": {TASKS_EXTENSION: {}}})
    headers = {**AUTH, "MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "tasks/get"}
    for name, code in ((None, HEADER_MISMATCH), ("t2", HEADER_MISMATCH), ("t1", INVALID_PARAMS)):
        status, _, payload = call(endpoint.server_address[1], body=body, headers={**headers, **({"Mcp-Name": name} if name else {})})
        assert status == 400 and payload["error"]["code"] == code
