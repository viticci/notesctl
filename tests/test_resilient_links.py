import http.client
import json
import plistlib
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from notesctl import cli, private as private_mod
from notesctl import link_service_runtime
from notesctl import resilient_links
from notesctl import resolver_server
from notesctl import tailnet
from notesctl.paragraph_links import AnchorStore, ParagraphLinkBusyError, ParagraphLinkError


ANCHOR = "44444444-4444-4444-8444-444444444444"
READY_CAPABILITY_HOST = {
    "available": True,
    "ready": True,
    "protocolVersion": resilient_links.read_broker.PROTOCOL_VERSION,
    "expectedProtocolVersion": resilient_links.read_broker.PROTOCOL_VERSION,
    "socket": {"secure": True},
    "launchAgent": {"loaded": True},
    "error": None,
}


def test_link_service_native_protocol_matches_capability_host():
    assert (
        link_service_runtime.PROTOCOL_VERSION
        == resilient_links.read_broker.PROTOCOL_VERSION
    )
    assert link_service_runtime.PRIVATE_PROTOCOL_VERSION == private_mod.PRIVATE_PROTOCOL_VERSION
    assert (
        link_service_runtime.REQUIRED_PRIVATE_ACTIONS
        == private_mod.REQUIRED_PRIVATE_ACTIONS
    )


def test_link_service_native_transaction_sends_current_shared_contract(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="nctl-link-", dir="/tmp") as temporary:
        socket_path = Path(temporary) / "host.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(socket_path))
        socket_path.chmod(0o600)
        listener.listen(1)
        captured = {}
        errors = []

        def receive_exact(connection, size):
            payload = b""
            while len(payload) < size:
                chunk = connection.recv(size - len(payload))
                if not chunk:
                    raise AssertionError("client closed the contract test socket")
                payload += chunk
            return payload

        def serve():
            try:
                connection, _address = listener.accept()
                with connection:
                    size = int.from_bytes(receive_exact(connection, 4), "big")
                    captured.update(json.loads(receive_exact(connection, size)))
                    response = json.dumps(
                        {
                            "protocolVersion": resilient_links.read_broker.PROTOCOL_VERSION,
                            "status": "ok",
                            "paragraphLinkResult": {
                                "schemaVersion": 1,
                                "ok": True,
                                "result": {"transaction": "ok"},
                            },
                        },
                        separators=(",", ":"),
                    ).encode()
                    connection.sendall(len(response).to_bytes(4, "big") + response)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=serve)
        thread.start()
        monkeypatch.setenv(link_service_runtime.SOCKET_ENV, str(socket_path))
        try:
            result = link_service_runtime._native_transaction(
                {"schemaVersion": 1, "operation": "resolve"},
                timeout=2,
            )
        finally:
            thread.join(timeout=2)
            listener.close()

        assert errors == []
        assert result == {"transaction": "ok"}
        assert captured["protocolVersion"] == resilient_links.read_broker.PROTOCOL_VERSION
        assert captured["operation"] == "paragraphLinkNative"
        assert captured["privateContract"] == {
            "version": private_mod.PRIVATE_PROTOCOL_VERSION,
            "requiredActions": sorted(private_mod.REQUIRED_PRIVATE_ACTIONS),
        }
        assert captured["capabilities"] == []
        assert captured["outputCapabilities"] == []


def _valid_config() -> dict:
    return {
        "version": resilient_links.CONFIG_VERSION,
        "enabled": True,
        "baseUrl": "https://mac.example.ts.net:9390",
        "dnsName": "mac.example.ts.net",
        "loopbackPort": 9391,
        "httpsPort": 9390,
    }


@pytest.fixture(autouse=True)
def _ready_capability_host(monkeypatch):
    monkeypatch.setattr(
        resilient_links,
        "capability_host_status",
        lambda: dict(READY_CAPABILITY_HOST),
    )


def test_resilient_url_requires_enabled_https_config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(path))
    with pytest.raises(ParagraphLinkError, match="not set up"):
        resilient_links.resilient_url(ANCHOR)

    path.write_text(json.dumps(_valid_config()), encoding="utf-8")
    assert resilient_links.resilient_url(ANCHOR) == (
        f"https://mac.example.ts.net:9390/paragraph/{ANCHOR}"
    )


def test_status_reports_optional_setup_without_affecting_core(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(tmp_path / "missing.json"))
    monkeypatch.setenv("NOTESCTL_RESOLVER_LAUNCH_AGENT", str(tmp_path / "missing.plist"))
    monkeypatch.setattr(
        resilient_links,
        "tailscale_status",
        lambda: {
            "installed": True,
            "ready": True,
            "state": "ready",
            "dnsName": "mac.example",
        },
    )
    monkeypatch.setattr(resilient_links, "_agent_loaded", lambda: False)
    monkeypatch.setattr(resilient_links, "_health", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        resilient_links.url_handler,
        "status",
        lambda: {
            "available": True,
            "unprivileged": True,
            "resolverExecutable": "/tmp/NotesCTL Link Service",
            "resolverExecutableReady": True,
        },
    )

    result = resilient_links.status()

    assert result["status"] == "setup_required"
    assert result["available"] is False
    assert result["tailscale"]["ready"] is True
    assert result["capabilityHost"]["ready"] is True
    assert result["linkService"]["unprivileged"] is True
    assert "notesAccess" not in result


def test_enable_writes_private_config_after_agent_and_serve_are_ready(
    tmp_path, monkeypatch
):
    config = tmp_path / "resilient.json"
    agent = tmp_path / "resolver.plist"
    agent.write_bytes(plistlib.dumps({"Label": resilient_links.RESOLVER_LABEL}))
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(config))
    monkeypatch.setenv("NOTESCTL_RESOLVER_LAUNCH_AGENT", str(agent))
    monkeypatch.setattr(
        resilient_links,
        "tailscale_status",
        lambda: {
            "installed": True,
            "ready": True,
            "state": "ready",
            "dnsName": "mac.example",
        },
    )
    monkeypatch.setattr(tailnet, "tailscale_path", lambda: tmp_path / "tailscale")
    monkeypatch.setattr(resilient_links, "_bootstrap_agent", lambda: None)
    monkeypatch.setattr(resilient_links, "_health", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(resilient_links, "_agent_loaded", lambda: True)
    monkeypatch.setattr(
        resilient_links.url_handler,
        "status",
        lambda: {
            "available": True,
            "unprivileged": True,
            "resolverExecutable": "/tmp/NotesCTL Link Service",
            "resolverExecutableReady": True,
        },
    )
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(tailnet.subprocess, "run", fake_run)
    monkeypatch.setattr(resilient_links.subprocess, "run", fake_run)

    result = resilient_links.enable()

    assert result["available"] is True
    assert result["baseUrl"] == "https://mac.example:9390"
    published = [command for command in calls if "--https=9390" in command and "off" not in command]
    assert published and published[0][-1] == "http://127.0.0.1:9391"
    assert config.stat().st_mode & 0o777 == 0o600
    assert resilient_links.active_marker_path().stat().st_mode & 0o777 == 0o600


FOREIGN_ROUTE = "http://127.0.0.1:8080"
WITHDRAW_ROOT_9390 = ["serve", "--yes", "--https=9390", "--set-path=/", "off"]


def _tailscale_with_9390_route(tmp_path, monkeypatch, route):
    """Fake tailscale whose 9390 "/" route starts as ``route``."""

    binary = tmp_path / "tailscale"
    binary.touch()
    state = {"route": route}
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        arguments = command[1:]
        stdout = ""
        if arguments == ["serve", "status", "--json"] and state["route"]:
            stdout = json.dumps(
                {"Web": {"mac.example:9390": {"Handlers": {"/": {"Proxy": state["route"]}}}}}
            )
        elif arguments[:2] == ["serve", "--bg"]:
            state["route"] = arguments[-1]
        elif arguments[-1:] == ["off"]:
            state["route"] = None
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(tailnet, "tailscale_path", lambda: binary)
    monkeypatch.setattr(tailnet.subprocess, "run", fake_run)
    return calls, state


def _withdrawals(calls):
    return [command[1:] for command in calls if command[-1] == "off"]


def _ready_for_setup(tmp_path, monkeypatch):
    agent = tmp_path / "resolver.plist"
    agent.write_bytes(plistlib.dumps({"Label": resilient_links.RESOLVER_LABEL}))
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(tmp_path / "resilient.json"))
    monkeypatch.setenv("NOTESCTL_RESOLVER_LAUNCH_AGENT", str(agent))
    monkeypatch.setattr(
        resilient_links,
        "tailscale_status",
        lambda: {"installed": True, "ready": True, "state": "ready", "dnsName": "mac.example"},
    )
    monkeypatch.setattr(resilient_links, "_bootstrap_agent", lambda: None)
    monkeypatch.setattr(resilient_links, "_agent_loaded", lambda: True)
    monkeypatch.setattr(
        resilient_links.url_handler,
        "status",
        lambda: {
            "available": True,
            "unprivileged": True,
            "resolverExecutable": "/tmp/NotesCTL Link Service",
            "resolverExecutableReady": True,
        },
    )


def test_refused_setup_leaves_a_foreign_route_published(tmp_path, monkeypatch):
    _ready_for_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(resilient_links, "_health", lambda *_args, **_kwargs: True)
    calls, state = _tailscale_with_9390_route(tmp_path, monkeypatch, FOREIGN_ROUTE)

    with pytest.raises(ParagraphLinkError, match=f"already serves {FOREIGN_ROUTE}"):
        resilient_links.enable()

    assert _withdrawals(calls) == []
    assert state["route"] == FOREIGN_ROUTE


def test_timed_out_setup_withdraws_its_own_route_once(tmp_path, monkeypatch):
    _ready_for_setup(tmp_path, monkeypatch)
    # The local resolver answers; the tailnet endpoint never does.
    monkeypatch.setattr(
        resilient_links,
        "_health",
        lambda url, **_kwargs: url.startswith("http://127.0.0.1:"),
    )
    clock = {"now": 0.0}
    monkeypatch.setattr(
        resilient_links,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock["now"],
            sleep=lambda seconds: clock.update(now=clock["now"] + seconds),
        ),
    )
    calls, state = _tailscale_with_9390_route(tmp_path, monkeypatch, None)

    with pytest.raises(ParagraphLinkError, match="did not become reachable"):
        resilient_links.enable()

    assert _withdrawals(calls) == [WITHDRAW_ROOT_9390]
    assert state["route"] is None


@pytest.mark.parametrize(
    ("configured", "route", "withdrawn"),
    [
        (False, FOREIGN_ROUTE, False),
        (True, FOREIGN_ROUTE, False),
        (True, "http://127.0.0.1:9391", True),
    ],
)
def test_disable_withdraws_only_the_resolver_route(
    tmp_path, monkeypatch, configured, route, withdrawn
):
    config = tmp_path / "resilient.json"
    if configured:
        config.write_text(json.dumps(_valid_config()), encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(config))
    monkeypatch.setenv("NOTESCTL_RESOLVER_ACTIVE_MARKER", str(tmp_path / "resolver-active"))
    monkeypatch.setattr(resilient_links, "_health", lambda *_args, **_kwargs: False)
    calls, state = _tailscale_with_9390_route(tmp_path, monkeypatch, route)

    assert resilient_links.disable()["status"] == "disabled"

    assert _withdrawals(calls) == ([WITHDRAW_ROOT_9390] if withdrawn else [])
    assert state["route"] == (None if withdrawn else route)


def test_resolver_health_treats_a_non_http_listener_as_not_ready():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def answer_with_a_banner():
            connection, _address = listener.accept()
            with connection:
                connection.recv(1024)
                connection.sendall(b"SSH-2.0-OpenSSH_9.8\r\n")

        thread = threading.Thread(target=answer_with_a_banner, daemon=True)
        thread.start()
        assert resilient_links._health(f"http://127.0.0.1:{port}/health") is False
        thread.join(timeout=5)


def test_disable_removes_active_marker_and_config(tmp_path, monkeypatch):
    config = tmp_path / "resilient.json"
    config.write_text(json.dumps(_valid_config()), encoding="utf-8")
    marker = tmp_path / "resolver-active"
    marker.write_text("active\n", encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(config))
    monkeypatch.setenv("NOTESCTL_RESOLVER_ACTIVE_MARKER", str(marker))
    monkeypatch.setattr(resilient_links, "tailscale_path", lambda: None)
    monkeypatch.setattr(resilient_links, "_health", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        resilient_links.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )

    result = resilient_links.disable()

    assert result == {
        "status": "disabled",
        "available": False,
        "localResolverReady": False,
    }
    assert not marker.exists()
    assert not config.exists()


def test_enable_requires_link_service_health_not_notes_access(monkeypatch):
    monkeypatch.setattr(
        resilient_links,
        "tailscale_status",
        lambda: {
            "installed": True,
            "ready": True,
            "state": "ready",
            "dnsName": "mac.example",
        },
    )
    monkeypatch.setattr(
        resilient_links.url_handler,
        "status",
        lambda: {"available": False, "unprivileged": True},
    )

    with pytest.raises(ParagraphLinkError, match="Link Service is not ready"):
        resilient_links.enable()


def test_enable_requires_capability_host_readiness(monkeypatch):
    monkeypatch.setattr(
        resilient_links,
        "tailscale_status",
        lambda: {
            "installed": True,
            "ready": True,
            "state": "ready",
            "dnsName": "mac.example",
        },
    )
    monkeypatch.setattr(
        resilient_links,
        "capability_host_status",
        lambda: {"available": True, "ready": False},
    )

    with pytest.raises(ParagraphLinkError, match="Capability Host is not ready"):
        resilient_links.enable()


@pytest.mark.parametrize(
    "update",
    [
        {},
        {"enabled": "true"},
        {"baseUrl": []},
        {"dnsName": {}},
        {"loopbackPort": []},
        {"httpsPort": True},
        {"baseUrl": "file:///tmp/resolver", "dnsName": "resolver"},
        {"baseUrl": "https://other.example:9390"},
    ],
)
def test_malformed_resilient_config_falls_back_to_safe_defaults(tmp_path, monkeypatch, update):
    payload = {"version": resilient_links.CONFIG_VERSION}
    payload.update(update)
    config = tmp_path / "resilient-links.json"
    config.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(config))
    monkeypatch.setattr(resilient_links, "tailscale_status", lambda: {"ready": False})
    monkeypatch.setattr(
        resilient_links.url_handler,
        "status",
        lambda: {"available": False, "unprivileged": True},
    )
    monkeypatch.setattr(resilient_links, "_agent_loaded", lambda: False)
    monkeypatch.setattr(resilient_links, "_health", lambda *_args, **_kwargs: False)

    result = resilient_links.status(check_remote=True)

    assert result["status"] == "setup_required"
    assert result["configured"] is False
    assert result["baseUrl"] is None
    assert result["loopbackPort"] == resilient_links.DEFAULT_LOOPBACK_PORT
    assert result["httpsPort"] == resilient_links.DEFAULT_HTTPS_PORT


def test_recursive_resilient_config_has_stable_cli_json(tmp_path, monkeypatch, capsys):
    config = tmp_path / "resilient-links.json"
    config.write_text("[" * 1100 + "0" + "]" * 1100, encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(config))
    monkeypatch.setenv(
        "NOTESCTL_RESOLVER_LAUNCH_AGENT",
        str(tmp_path / "missing-resolver.plist"),
    )
    monkeypatch.setattr(resilient_links, "tailscale_path", lambda: None)
    monkeypatch.setattr(resilient_links, "_agent_loaded", lambda: False)
    monkeypatch.setattr(resilient_links, "_health", lambda *_args, **_kwargs: False)
    link_service = tmp_path / "missing-link-service.app"
    monkeypatch.setattr(
        resilient_links.url_handler,
        "status",
        lambda: {
            "status": "error",
            "available": False,
            "appPath": str(link_service),
            "bundleIdentifier": None,
            "unprivileged": True,
            "resolverExecutable": str(
                link_service / "Contents/MacOS/NotesCTL Link Service"
            ),
            "resolverExecutableReady": False,
        },
    )

    return_code = cli.main(["paragraph-link", "status", "--json"])

    captured = capsys.readouterr()
    assert return_code == 1
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "status": "setup_required",
        "available": False,
        "configured": False,
        "active": False,
        "baseUrl": None,
        "loopbackPort": resilient_links.DEFAULT_LOOPBACK_PORT,
        "httpsPort": resilient_links.DEFAULT_HTTPS_PORT,
        "tailscale": {
            "installed": False,
            "ready": False,
            "state": "not_installed",
            "downloadUrl": resilient_links.TAILSCALE_DOWNLOAD_URL,
        },
        "capabilityHost": READY_CAPABILITY_HOST,
        "linkService": {
            "status": "error",
            "available": False,
            "appPath": str(link_service),
            "bundleIdentifier": None,
            "unprivileged": True,
            "resolverExecutable": str(
                link_service / "Contents/MacOS/NotesCTL Link Service"
            ),
            "resolverExecutableReady": False,
        },
        "resolverExecutable": str(
            link_service / "Contents/MacOS/NotesCTL Link Service"
        ),
        "resolverExecutableReady": False,
        "launchAgent": {
            "path": str(resilient_links.launch_agent_path()),
            "installed": False,
            "loaded": False,
        },
        "localResolverReady": False,
        "remoteResolverReady": None,
    }


def test_valid_resilient_config_is_normalized(tmp_path, monkeypatch):
    config = tmp_path / "resilient-links.json"
    payload = {**_valid_config(), "baseUrl": "https://mac.example.ts.net:9390/"}
    config.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(config))

    assert resilient_links._read_config() == _valid_config()
def test_resolver_loaded_state_is_bound_to_this_installation(tmp_path, monkeypatch):
    agent = tmp_path / "resolver.plist"
    handler = tmp_path / "prefix/NotesCTL URL Handler"
    agent.write_bytes(
        plistlib.dumps(
            {
                "Label": resilient_links.RESOLVER_LABEL,
                "ProgramArguments": [
                    str(handler),
                    "--run-resolver",
                    "--port",
                    "9391",
                ],
            }
        )
    )
    monkeypatch.setenv("NOTESCTL_RESOLVER_LAUNCH_AGENT", str(agent))

    def completed(stdout):
        return subprocess.CompletedProcess(["launchctl"], 0, stdout, "")

    monkeypatch.setattr(
        resilient_links.subprocess,
        "run",
        lambda *_args, **_kwargs: completed("program = /another/install/handler\n"),
    )
    assert resilient_links._agent_loaded() is False

    monkeypatch.setattr(
        resilient_links.subprocess,
        "run",
        lambda *_args, **_kwargs: completed(
            f"path = {agent}\nprogram = {handler}\n"
        ),
    )
    assert resilient_links._agent_loaded() is True


def test_invalid_config_cannot_be_written_or_used_for_a_resilient_url(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "NOTESCTL_RESILIENT_LINKS_CONFIG",
        str(tmp_path / "resilient-links.json"),
    )

    with pytest.raises(ParagraphLinkError, match="invalid resilient-links configuration"):
        resilient_links._write_config({"version": resilient_links.CONFIG_VERSION})
    with pytest.raises(ParagraphLinkError, match="not set up"):
        resilient_links.resilient_url(
            "44444444-4444-4444-8444-444444444444",
            config={"version": resilient_links.CONFIG_VERSION},
        )


def test_resolver_serves_health_and_content_free_landing_page(monkeypatch):
    calls = []

    class FakeService:
        def heal(self, anchor, *, settle_seconds=0, wait_for_operation=True):
            assert anchor.upper() == ANCHOR
            assert wait_for_operation is False
            calls.append(settle_seconds)
            return {
                "directUrl": "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111&paragraphID=33333333-3333-4333-8333-333333333333",
                "noteUrl": "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111",
                "healed": False,
            }

    monkeypatch.setattr(resolver_server, "LinkParagraphService", FakeService)
    server = resolver_server.ResolverServer(("127.0.0.1", 0), resolver_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urlopen(f"{base}/health") as response:
            assert response.status == 200
        with urlopen(f"{base}/paragraph/{ANCHOR}") as response:
            body = response.read().decode()
            assert "Open exact paragraph" in body
            assert "Open note instead" in body
            assert "Resolve again" in body
            assert "sessionStorage" in body
            assert "applenotes://showNote" in body
            assert "prefers-color-scheme:dark" in body
            assert ".secondary{background:#393525;color:#ffe49a" in body
            assert "Target paragraph text" not in body
            assert response.headers["Cache-Control"].startswith("no-store")
            assert "default-src 'none'" in response.headers["Content-Security-Policy"]
        with pytest.raises(HTTPError) as caught:
            urlopen(f"{base}/paragraph/not-a-uuid")
        assert caught.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
    assert calls == [resolver_server.RESOLVE_SETTLE_SECONDS]


def test_repaired_landing_page_waits_longer_and_posts_notification(monkeypatch):
    notified = []

    class FakeService:
        def heal(self, _anchor, *, settle_seconds=0, wait_for_operation=True):
            assert wait_for_operation is False
            return {
                "directUrl": "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111&paragraphID=33333333-3333-4333-8333-333333333333",
                "noteUrl": "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111",
                "healed": True,
            }

    monkeypatch.setattr(resolver_server, "LinkParagraphService", FakeService)
    monkeypatch.setattr(resolver_server, "notify_repair", lambda: notified.append(True))
    server = resolver_server.ResolverServer(("127.0.0.1", 0), resolver_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(
            f"http://127.0.0.1:{server.server_port}/paragraph/{ANCHOR}"
        ) as response:
            body = response.read().decode()
        assert "Paragraph link repaired" in body
        assert f"delay={resolver_server.HEALED_OPEN_DELAY_MS}" in body
        assert notified == [True]
    finally:
        server.shutdown()
        server.server_close()


def test_anchor_operation_lock_can_fail_without_waiting(tmp_path):
    store = AnchorStore(tmp_path / "paragraph-links.json")
    store.save(
        {
            "id": ANCHOR,
            "noteIdentifier": "11111111-1111-4111-8111-111111111111",
            "paragraphId": "33333333-3333-4333-8333-333333333333",
            "paragraphIndex": 1,
            "text": "Target",
        }
    )
    service = link_service_runtime.LinkParagraphService(store=store)

    with store.operation_lock(ANCHOR):
        started = time.monotonic()
        with pytest.raises(ParagraphLinkBusyError, match="already in progress"):
            service.heal(ANCHOR, wait_for_operation=False)
        assert time.monotonic() - started < 0.1


def test_resolver_returns_stable_json_when_anchor_heal_is_in_progress(monkeypatch):
    class BusyService:
        def heal(self, _anchor, *, settle_seconds=0, wait_for_operation=True):
            assert wait_for_operation is False
            raise ParagraphLinkBusyError("busy")

    monkeypatch.setattr(resolver_server, "LinkParagraphService", BusyService)
    server = resolver_server.ResolverServer(("127.0.0.1", 0), resolver_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(HTTPError) as caught:
            urlopen(f"http://127.0.0.1:{server.server_port}/paragraph/{ANCHOR}")
        assert caught.value.code == 429
        assert json.loads(caught.value.read())["code"] == "paragraph_heal_in_progress"
    finally:
        server.shutdown()
        server.server_close()


def test_resolver_bounds_concurrent_workers_and_rejects_saturation(monkeypatch):
    release = threading.Event()
    all_started = threading.Event()
    started = 0
    started_lock = threading.Lock()

    class BlockingService:
        def heal(self, _anchor, *, settle_seconds=0, wait_for_operation=True):
            nonlocal started
            assert wait_for_operation is False
            with started_lock:
                started += 1
                if started == 2:
                    all_started.set()
            assert release.wait(timeout=2)
            return {
                "directUrl": "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111",
                "noteUrl": "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111",
                "healed": False,
            }

    monkeypatch.setattr(resolver_server, "LinkParagraphService", BlockingService)
    server = resolver_server.ResolverServer(
        ("127.0.0.1", 0),
        resolver_server.Handler,
        max_workers=2,
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    url = f"http://127.0.0.1:{server.server_port}/paragraph/{ANCHOR}"
    results = []

    def request() -> None:
        with urlopen(url, timeout=2) as response:
            results.append(response.status)

    workers = [threading.Thread(target=request) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        assert all_started.wait(timeout=1)
        with pytest.raises(HTTPError) as caught:
            urlopen(url, timeout=1)
        assert caught.value.code == 503
        assert json.loads(caught.value.read())["code"] == "server_busy"
        assert started == 2
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=2)
        server.shutdown()
        server.server_close()
    assert results == [200, 200]


def test_resolver_expires_incomplete_headers_and_releases_worker():
    server = resolver_server.ResolverServer(
        ("127.0.0.1", 0),
        resolver_server.Handler,
        max_workers=1,
        request_io_deadline=0.1,
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    slow = socket.create_connection(("127.0.0.1", server.server_port), timeout=1)
    try:
        slow.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1")
        time.sleep(0.2)
        with urlopen(f"http://127.0.0.1:{server.server_port}/health", timeout=1) as response:
            assert response.status == 200
    finally:
        slow.close()
        server.shutdown()
        server.server_close()


def test_repair_notification_is_constant_and_best_effort(monkeypatch):
    calls = []
    monkeypatch.setattr(
        resolver_server.subprocess,
        "run",
        lambda command, **kwargs: calls.append((command, kwargs)),
    )

    resolver_server.notify_repair()

    assert calls[0][0][0] == "/usr/bin/osascript"
    assert "NotesCTL repaired a paragraph link" in calls[0][0][-1]
    assert calls[0][1]["timeout"] == 5


def test_resolver_request_for_an_unknown_anchor_leaves_no_lock_file(
    tmp_path, monkeypatch
):
    registry = tmp_path / "paragraph-links.json"
    monkeypatch.setenv("NOTESCTL_PARAGRAPH_LINK_STORE", str(registry))
    monkeypatch.setattr(
        link_service_runtime,
        "_native_transaction",
        lambda *_args, **_kwargs: pytest.fail("unknown anchor reached the host"),
    )
    server = resolver_server.ResolverServer(("127.0.0.1", 0), resolver_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(HTTPError) as caught:
            urlopen(f"http://127.0.0.1:{server.server_port}/paragraph/{ANCHOR}")
        assert caught.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
    assert list(tmp_path.glob("paragraph-link-*.lock")) == []


def test_deleting_an_anchor_removes_its_lock_file(tmp_path):
    store = AnchorStore(tmp_path / "paragraph-links.json")
    store.save(
        {
            "id": ANCHOR,
            "noteIdentifier": "11111111-1111-4111-8111-111111111111",
            "paragraphId": "33333333-3333-4333-8333-333333333333",
            "paragraphIndex": 1,
            "text": "Target",
        }
    )
    with store.operation_lock(ANCHOR):
        pass

    store.delete(ANCHOR)

    assert list(tmp_path.glob("paragraph-link-*.lock")) == []


def test_resolver_refuses_a_paragraph_request_for_a_foreign_host(monkeypatch):
    calls = []

    class RecordingService:
        def heal(self, anchor, **_kwargs):
            calls.append(anchor)
            raise ParagraphLinkError("not found")

    monkeypatch.setattr(resolver_server, "LinkParagraphService", RecordingService)
    server = resolver_server.ResolverServer(("127.0.0.1", 0), resolver_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        statuses = {}
        for host in ("evil.example", "mac.tail0000.ts.net:9390"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("GET", f"/paragraph/{ANCHOR}", headers={"Host": host})
            response = connection.getresponse()
            response.read()
            connection.close()
            statuses[host] = response.status
    finally:
        server.shutdown()
        server.server_close()
    # A rebinding page is refused before any work; the tailnet name is served.
    assert statuses == {"evil.example": 403, "mac.tail0000.ts.net:9390": 404}
    assert calls == [ANCHOR]
