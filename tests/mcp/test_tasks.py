"""Long-running calls: the Tasks extension, and transcriptions that can be stopped."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from notesctl.mcp import TASKS_EXTENSION, tasks
from notesctl.mcp.executor import Executor
from notesctl.mcp.http_transport import LOOPBACK_HOSTS, MCPHTTPServer
from notesctl.mcp.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND, MISSING_CLIENT_CAPABILITY, JsonRpcError
from notesctl.mcp.protocol import MODERN_VERSION
from notesctl.mcp.server import Dispatcher
from notesctl.store import NotesStore
from tests.mcp.test_http_transport import AUTH, TOKEN
from tests.mcp.test_protocol_eras import modern

TASKS = {"extensions": {TASKS_EXTENSION: {}}}
FOLDERS = {"name": "notesctl_folders", "arguments": {}}


@pytest.fixture
def slow(monkeypatch: pytest.MonkeyPatch):
    """A dispatcher whose commands block until released, with a short grace period."""

    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.05)
    executor = Executor()
    release = threading.Event()
    ran: list[list[str]] = []

    def blocked(argv, stdin_text):
        ran.append(argv)
        assert release.wait(5)
        return 0, "[]", ""

    monkeypatch.setattr(executor, "_invoke", blocked)
    yield Dispatcher(executor=executor), release, ran
    release.set()
    executor.close()


def task(dispatcher: Dispatcher, method: str, task_id: str, capabilities: dict = TASKS) -> dict:
    return dispatcher.handle(modern(method, {"taskId": task_id}, capabilities=capabilities))


def wait_until(dispatcher: Dispatcher, task_id: str, *statuses: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = task(dispatcher, "tasks/get", task_id)["result"]
        if state["status"] in statuses:
            return state
        time.sleep(0.02)
    raise AssertionError(state)


def test_a_slow_call_becomes_a_task_that_delivers_the_same_result(slow) -> None:
    dispatcher, release, _ = slow
    created = dispatcher.handle(modern("tools/call", FOLDERS, capabilities=TASKS))["result"]
    assert created["resultType"] == "task" and created["status"] == "working"
    assert created["ttlMs"] >= tasks.KEEP_SECONDS * 1000 and "structuredContent" not in created
    working = task(dispatcher, "tasks/get", created["taskId"])["result"]
    assert working["resultType"] == "complete" and working["status"] == "working" and "result" not in working
    release.set()
    finished = wait_until(dispatcher, created["taskId"], "completed")
    assert finished["result"]["resultType"] == "complete"
    assert finished["result"]["structuredContent"]["succeeded"] is True and finished["result"]["isError"] is False


def test_a_fast_call_or_an_undeclared_client_gets_a_plain_result(slow) -> None:
    dispatcher, release, _ = slow
    threading.Timer(0.3, release.set).start()
    plain = dispatcher.handle(modern("tools/call", FOLDERS, capabilities={}))["result"]
    assert plain["resultType"] == "complete" and plain["structuredContent"]["succeeded"] is True
    fast = dispatcher.handle(modern("tools/call", FOLDERS, capabilities=TASKS))["result"]
    assert fast["resultType"] == "complete"


def test_cancelling_a_queued_write_stops_it_but_a_running_one_finishes(slow) -> None:
    dispatcher, release, ran = slow
    trash = {"name": "notesctl_trash", "arguments": {"note_uuid": "0A1B2C3D-0000-4000-8000-000000000042", "folder_identifier": "F", "revision_before": "r"}}
    running = dispatcher.handle(modern("tools/call", trash, capabilities=TASKS))["result"]["taskId"]
    queued = dispatcher.handle(modern("tools/call", trash, capabilities=TASKS))["result"]["taskId"]
    for task_id in (running, queued):
        assert task(dispatcher, "tasks/cancel", task_id)["result"]["resultType"] == "complete"
    release.set()
    assert wait_until(dispatcher, queued, "cancelled", "completed")["status"] == "cancelled"
    assert "result" in wait_until(dispatcher, running, "cancelled", "completed")
    assert len(ran) == 1


def test_closing_the_server_releases_a_call_that_waits(slow) -> None:
    dispatcher, release, ran = slow
    running, queued = (dispatcher.handle(modern("tools/call", FOLDERS, capabilities=TASKS))["result"]["taskId"] for _ in range(2))
    dispatcher.executor.close()
    assert wait_until(dispatcher, queued, "cancelled") and len(ran) == 1
    release.set()
    wait_until(dispatcher, running, "completed")


def test_calls_waiting_behind_one_the_host_refused_get_the_same_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each would wait another 45 seconds at the host, so the app would give up on it, retry it, and save twice."""

    executor = Executor()
    refuse, ran = threading.Event(), []

    def invoke(argv, _stdin):
        ran.append(argv)
        if len(ran) > 1:
            return 0, "[]", ""
        assert refuse.wait(5)
        return 1, '{"status": "error", "code": "broker_busy", "message": "busy"}', ""

    monkeypatch.setattr(executor, "_invoke", invoke)
    answers: list[tuple[int, str, str]] = []
    calls = [threading.Thread(target=lambda: answers.append(executor.run_raw(["folders"]))) for _ in range(2)]
    try:
        for thread in calls:
            thread.start()
        time.sleep(0.1)
        refuse.set()
        for thread in calls:
            thread.join(5)
        assert [answer[0] for answer in answers] == [1, 1] and len(ran) == 1
        assert executor.run_raw(["folders"])[0] == 0  # sent after the refusal, so it runs
    finally:
        executor.close()


def test_hanging_up_on_the_http_endpoint_cancels_a_queued_write(slow) -> None:
    dispatcher, release, ran = slow
    httpd = MCPHTTPServer(("127.0.0.1", 0), token=TOKEN, allowed_hosts=LOOPBACK_HOSTS, executor=dispatcher.executor)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    body = json.dumps(modern("tools/call", FOLDERS, capabilities={}))
    headers = {**AUTH, "Content-Type": "application/json", "MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "tools/call", "Mcp-Name": "notesctl_folders"}
    running, queued = (http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10) for _ in range(2))
    try:
        running.request("POST", "/notesctl", body, headers)
        deadline = time.monotonic() + 5
        while not ran and time.monotonic() < deadline:
            time.sleep(0.02)
        queued.request("POST", "/notesctl", body, headers)
        while dispatcher.executor._pool._work_queue.empty() and time.monotonic() < deadline:
            time.sleep(0.02)
        queued.close()
        time.sleep(0.1)
        release.set()
        assert running.getresponse().status == 200
        dispatcher.executor._pool.submit(int).result(5)  # the queue is empty, so the second call had its turn
    finally:
        running.close()
        httpd.shutdown()
        httpd.server_close()
    assert len(ran) == 1


def test_task_errors(slow) -> None:
    dispatcher, _, _ = slow
    assert task(dispatcher, "tasks/get", "nope")["error"]["code"] == INVALID_PARAMS
    refused = task(dispatcher, "tasks/get", "nope", capabilities={})["error"]
    assert refused["code"] == MISSING_CLIENT_CAPABILITY
    assert refused["data"] == {"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}}
    assert task(dispatcher, "tasks/list", "x")["error"]["code"] == METHOD_NOT_FOUND


def test_a_protocol_error_is_direct_within_the_grace_period_and_failed_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.05)
    store = tasks.TaskStore()

    def refuse(delay: float):
        def work(cancelled):
            time.sleep(delay)
            raise JsonRpcError(INVALID_PARAMS, "bad argument")

        return work

    with pytest.raises(JsonRpcError, match="bad argument"):
        store.call("Tool", refuse(0), request_cancelled=lambda: False)
    handle = store.call("Tool", refuse(0.2), request_cancelled=lambda: False)
    time.sleep(0.4)
    state = store.get(handle["taskId"])
    assert state["status"] == "failed" and state["error"] == {"code": INVALID_PARAMS, "message": "bad argument"}


def test_results_expire_an_hour_after_the_work_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0)
    store = tasks.TaskStore()
    release = threading.Event()
    handle = store.call("Tool", lambda cancelled: {"done": release.wait(5)}, request_cancelled=lambda: False)
    kept = store._tasks[handle["taskId"]]
    kept.started -= 10 * tasks.KEEP_SECONDS  # a long job is never dropped while it runs
    assert store.get(handle["taskId"])["status"] == "working"
    release.set()
    assert kept.done.wait(5)
    assert store.get(handle["taskId"])["result"] == {"done": True}
    kept.finished -= tasks.KEEP_SECONDS + 1
    with pytest.raises(JsonRpcError, match="Unknown task"):
        store.get(handle["taskId"])


# ── Transcription ────────────────────────────────────────────────────────────


@pytest.fixture
def recording(mcp_store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The synthetic store's voice memo, and a speech helper whose body the test supplies."""

    with NotesStore(mcp_store) as store:
        note_id = next(str(note["id"]) for note in store.notes(limit=100) if note["title"] == "Voice Memo")
    helper, pid_file = tmp_path / "notesctl-transcribe", tmp_path / "helper.pid"
    monkeypatch.setenv("NOTESCTL_TRANSCRIBE_PATH", str(helper))

    def write(body: str) -> Path:
        helper.write_text(f"#!{sys.executable}\nimport json, os, sys, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\n{body}\n")
        helper.chmod(0o755)
        return pid_file

    call = {"name": "notesctl_transcribe_audio", "arguments": {"note_id": note_id, "locale": "it-IT"}}
    return call, write


def _helper_pid(pid_file: Path) -> int:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if pid_file.exists() and pid_file.read_text():
            return int(pid_file.read_text())
        time.sleep(0.02)
    raise AssertionError("the speech helper never started")


def _wait_for_exit(pid: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    raise AssertionError("the speech helper is still running")


def test_transcription_becomes_a_task_that_returns_the_transcript(recording, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.05)
    call, write = recording
    pid_file = write("time.sleep(1)\nprint(json.dumps({'status': 'ok', 'transcript': ' '.join(sys.argv[2:]), 'locale': 'it-IT'}))")
    dispatcher = Dispatcher()
    try:
        handle = dispatcher.handle(modern("tools/call", call, capabilities=TASKS))["result"]
        _helper_pid(pid_file)
        assert task(dispatcher, "tasks/get", handle["taskId"])["result"]["status"] == "working"
        result = wait_until(dispatcher, handle["taskId"], "completed")["result"]["structuredContent"]
    finally:
        dispatcher.executor.close()
    assert result["succeeded"] is True, result
    assert result["result"]["transcripts"][0]["transcript"] == "--locale it-IT"


def test_a_call_cancelled_behind_a_transcription_never_runs(recording, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.05)
    call, write = recording
    pid_file = write("time.sleep(60)")
    dispatcher = Dispatcher()
    ran: list[list[str]] = []
    monkeypatch.setattr(dispatcher.executor, "_invoke", lambda argv, _stdin: ran.append(argv) or (0, "[]", ""))
    try:
        transcription = dispatcher.handle(modern("tools/call", call, capabilities=TASKS))["result"]["taskId"]
        _helper_pid(pid_file)
        waiting, kept = (dispatcher.handle(modern("tools/call", FOLDERS, capabilities=TASKS))["result"]["taskId"] for _ in range(2))
        task(dispatcher, "tasks/cancel", waiting)
        assert wait_until(dispatcher, waiting, "cancelled") and ran == []
        task(dispatcher, "tasks/cancel", transcription)
        assert wait_until(dispatcher, kept, "completed") and len(ran) == 1
    finally:
        dispatcher.executor.close()


@pytest.mark.parametrize("how", ["tasks/cancel", "client gone", "request cancelled"])
def test_transcription_stops_with_its_task_its_request_or_its_client(how: str, recording, monkeypatch: pytest.MonkeyPatch) -> None:
    call, write = recording
    pid_file = write("time.sleep(60)")
    dispatcher = Dispatcher()
    try:
        if how == "request cancelled":
            def cancel_once_it_runs() -> None:
                _helper_pid(pid_file)
                dispatcher.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})

            threading.Thread(target=cancel_once_it_runs).start()
            assert dispatcher.handle(modern("tools/call", call, capabilities={})) is None
        else:
            monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.05)
            handle = dispatcher.handle(modern("tools/call", call, capabilities=TASKS))["result"]["taskId"]
            pid = _helper_pid(pid_file)
            if how == "tasks/cancel":
                task(dispatcher, "tasks/cancel", handle)
            else:
                dispatcher.client_gone()
            assert wait_until(dispatcher, handle, "cancelled")["status"] == "cancelled"
            _wait_for_exit(pid)
            return
        _wait_for_exit(_helper_pid(pid_file))
    finally:
        dispatcher.executor.close()


def test_transcription_stops_when_the_server_is_killed(recording) -> None:
    call, write = recording
    pid_file = write("time.sleep(60)")
    server = subprocess.Popen([sys.executable, "-m", "notesctl", "mcp", "serve"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
    try:
        server.stdin.write(json.dumps(modern("tools/call", call, capabilities={})) + "\n")
        server.stdin.flush()
        helper = _helper_pid(pid_file)
    finally:
        server.kill()
        server.wait()
        server.stdin.close()
    _wait_for_exit(helper)
