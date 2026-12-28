"""Endpoint config and token, Tailscale detection and Serve mounts, LaunchAgent plist, and remote snippets."""

from __future__ import annotations

import json
import io
import subprocess
from pathlib import Path

import pytest

from notesctl import preferences, tailnet
from notesctl.cli import main
from notesctl.mcp import http_transport, installers, tailscale


def test_config_is_private_and_the_token_rotates(tmp_path: Path) -> None:
    path = tmp_path / "mcp-http.json"
    config = http_transport.ensure_http_config(path=path)
    assert config["port"] == http_transport.HTTP_DEFAULT_PORT == 7363
    assert len(config["token"]) >= 32
    assert path.stat().st_mode & 0o777 == 0o600
    assert http_transport.ensure_http_config(path=path)["token"] == config["token"]
    assert http_transport.ensure_http_config(port=9999, path=path)["port"] == 9999
    rotated = http_transport.rotate_http_token(path=path)
    assert rotated["token"] != config["token"]
    assert http_transport.load_http_config(path)["token"] == rotated["token"]
    path.write_text("{}", encoding="utf-8")
    assert http_transport.load_http_config(path) is None


def test_config_failure_preserves_the_previous_token(tmp_path, monkeypatch):
    path = tmp_path / "mcp-http.json"
    original = http_transport.ensure_http_config(path=path)
    before = path.read_bytes()

    def fail_replace(*args):
        raise OSError("disk full")

    monkeypatch.setattr(http_transport.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        http_transport.save_http_config({**original, "token": "replacement"}, path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    path.write_bytes(b"{broken")
    with pytest.raises(ValueError, match="token was preserved"):
        http_transport.ensure_http_config(path=path)
    assert path.read_bytes() == b"{broken"


def test_allowed_hosts_include_the_tailscale_identity() -> None:
    hosts = http_transport.allowed_hosts_for({"tailscale": {"hostname": "Mac.Example.ts.net", "ips": ["100.1.2.3"]}, "allowedHosts": ["Other.Host"]})
    assert {"127.0.0.1", "localhost", "mac.example.ts.net", "100.1.2.3", "other.host"} <= hosts


@pytest.mark.parametrize("payload", [[], {"ok": True}, {"ok": True, "name": "another-service"}])
def test_health_rejects_an_unrelated_loopback_listener(monkeypatch, payload):
    monkeypatch.setattr(http_transport.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(payload).encode()))
    assert http_transport.http_health({"host": "127.0.0.1", "port": 7363})["ok"] is False


def _runner(payload: dict, monkeypatch: pytest.MonkeyPatch, calls: list | None = None):
    def run(argv, **kwargs):
        if calls is not None:
            calls.append(argv)
        if "status" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tailnet, "tailscale_path", lambda: Path("/opt/tailscale"))
    monkeypatch.setattr(tailnet.subprocess, "run", run)


def test_tailscale_status_reports_ips_and_https(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"BackendState": "Running", "Self": {"DNSName": "mac.example.ts.net.", "TailscaleIPs": ["100.1.2.3"]}, "CertDomains": ["mac.example.ts.net"], "CurrentTailnet": {"MagicDNSEnabled": True}}
    _runner(payload, monkeypatch)
    status = tailnet.tailscale_status()
    assert status["ready"] and status["dnsName"] == "mac.example.ts.net"
    assert status["ips"] == ["100.1.2.3"] and status["https"] is True and status["magicDNS"] is True
    payload["CertDomains"] = []
    assert tailnet.tailscale_status()["https"] is False


def test_path_mounts_are_read_published_and_withdrawn(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    serve = {"Web": {"mac.example.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:1"}, "/notesctl": {"Proxy": "http://127.0.0.1:7363"}}}}}
    _runner(serve, monkeypatch, calls)
    assert tailnet.mount_target("/notesctl") == "http://127.0.0.1:7363"
    assert tailnet.mount_target("/remctl") is None
    tailnet.publish_path(path="/notesctl", target="http://127.0.0.1:7363")
    assert calls[-1] == ["/opt/tailscale", "serve", "--bg", "--yes", "--https=443", "--set-path=/notesctl", "http://127.0.0.1:7363"]
    with pytest.raises(tailnet.TailnetError, match="already serves"):
        tailnet.publish_path(path="/notesctl", target="http://127.0.0.1:9999")
    with pytest.raises(tailnet.TailnetError, match="non-loopback"):
        tailnet.publish_path(path="/notesctl", target="http://0.0.0.0:7363")
    tailnet.withdraw_path(path="/notesctl")
    assert calls[-1] == ["/opt/tailscale", "serve", "--yes", "--https=443", "--set-path=/notesctl", "off"]


def test_publish_explains_a_missing_https_certificate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tailnet, "tailscale_path", lambda: Path("/opt/tailscale"))

    def run(argv, **kwargs):
        if "status" in argv:
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        return subprocess.CompletedProcess(argv, 1, "", "error: HTTPS certs are not enabled for this tailnet")

    monkeypatch.setattr(tailnet.subprocess, "run", run)
    with pytest.raises(tailnet.TailnetError, match="admin console"):
        tailnet.publish_path(path="/notesctl", target="http://127.0.0.1:7363")


def test_agent_plist_and_remote_snippets() -> None:
    plist = http_transport.http_agent_plist(Path("/Users/x/.local/bin/notesctl"))
    assert plist["Label"] == "net.macstories.notesctl.mcp-http"
    assert plist["ProgramArguments"] == ["/Users/x/.local/bin/notesctl", "mcp", "serve", "--http"]
    assert plist["KeepAlive"] is True and plist["RunAtLoad"] is True
    # Background would throttle every remote tool call (darwinbg CPU, I/O, and timers).
    assert plist["ProcessType"] == "Interactive"
    config = {"port": 7363, "token": "tok", "tailscale": {"hostname": "mac.example.ts.net", "path": "/notesctl"}}
    assert tailscale.tailscale_url(config) == "https://mac.example.ts.net/notesctl"
    snippets = tailscale.remote_snippets(config)
    assert "--transport http" in snippets["claude-code"] and "Bearer tok" in snippets["claude-code"]
    assert "--bearer-token-env-var NOTESCTL_MCP_TOKEN" in snippets["codex"]
    assert json.loads(snippets["claude-desktop"])["mcpServers"]["notesctl"]["args"][1] == "mcp-remote"
    assert json.loads(snippets["json"])["mcpServers"]["notesctl"]["headers"]["Authorization"] == "Bearer tok"
    text = tailscale.snippet_text(config)
    assert "https://mac.example.ts.net/notesctl" in text and "claude mcp add" in text


def test_install_fails_closed_without_prerequisites(monkeypatch: pytest.MonkeyPatch) -> None:
    for status, fragment in (
        ({"installed": False, "ready": False, "dnsName": None, "ips": [], "https": False}, "not installed"),
        ({"installed": True, "ready": False, "dnsName": None, "ips": [], "https": False}, "not connected"),
        ({"installed": True, "ready": True, "dnsName": "m.ts.net", "ips": [], "https": False}, "HTTPS"),
    ):
        monkeypatch.setattr(tailnet, "tailscale_status", lambda status=status: status)
        result = tailscale.install(Path("/x/notesctl"))
        assert result["ok"] is False and fragment in result["error"]


@pytest.fixture
def endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A connected endpoint on port 7363, a Tailscale stand-in, and no launchd."""

    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(tmp_path / "preferences.json"))
    config = http_transport.ensure_http_config()
    http_transport.save_http_config({**config, "tailscale": {"hostname": "mac.example.ts.net", "path": "/notesctl"}})
    state = {"route": "http://127.0.0.1:7363", "answers": True, "sticky": False, "refuses": False, "agent": ["installed"]}

    def run(argv, **kwargs):
        if not state["answers"]:
            raise subprocess.TimeoutExpired(argv, 8)
        if "status" in argv:
            handlers = {"/notesctl": {"Proxy": state["route"]}} if state["route"] else {}
            return subprocess.CompletedProcess(argv, 0, json.dumps({"Web": {"mac.example.ts.net:443": {"Handlers": handlers}}}), "")
        if state["refuses"]:
            return subprocess.CompletedProcess(argv, 1, "", "serve failed")
        if not state["sticky"]:
            state["route"] = None if argv[-1] == "off" else argv[-1]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tailnet, "tailscale_path", lambda: Path("/opt/tailscale"))
    monkeypatch.setattr(tailnet.subprocess, "run", run)
    monkeypatch.setattr(tailnet, "tailscale_status", lambda: {"installed": True, "ready": True, "dnsName": "mac.example.ts.net", "ips": [], "https": True})
    monkeypatch.setattr(tailscale, "install_http_agent", lambda launcher: state["agent"].append(http_transport.load_http_config()["port"]) or {"ok": True})
    monkeypatch.setattr(tailscale, "remove_http_agent", lambda: state["agent"].append("removed") or {"ok": True, "removed": True})
    monkeypatch.setattr(tailscale, "http_health", lambda config: {"ok": True})
    preferences.add_mcp_client("tailscale")
    return state


@pytest.mark.parametrize("failure", [{"answers": False}, {"sticky": True}])
def test_remove_changes_nothing_when_tailscale_does_not_confirm(endpoint, failure) -> None:
    before = http_transport.load_http_config()
    endpoint.update(failure)
    result = installers.uninstall_one("tailscale", dry_run=False)
    assert result["ok"] is False and "notesctl mcp uninstall tailscale" in result["error"]
    # The way out for someone who deleted Tailscale but kept its command.
    assert f"delete {http_transport.http_config_path()}" in result["error"]
    assert http_transport.load_http_config() == before
    assert endpoint["agent"] == ["installed"]
    assert preferences.mcp_installed_clients() == ["tailscale"]

    # Once Tailscale answers, the same command works, and then needs no Tailscale.
    endpoint.update(answers=True, sticky=False)
    assert installers.uninstall_one("tailscale", dry_run=False)["ok"] is True
    assert endpoint["route"] is None and preferences.mcp_installed_clients() == []
    endpoint.update(answers=False)
    assert tailscale.remove()["ok"] is True


def test_a_port_change_moves_our_own_route_and_a_failed_one_keeps_the_old_port(endpoint) -> None:
    endpoint.update(refuses=True)
    assert tailscale.install(Path("/x/notesctl"), port=7400)["ok"] is False
    assert http_transport.load_http_config()["port"] == 7363
    assert endpoint["agent"] == ["installed", 7400, 7363]

    endpoint.update(refuses=False)
    assert tailscale.install(Path("/x/notesctl"), port=7400)["ok"] is True
    assert endpoint["route"] == "http://127.0.0.1:7400"
    assert http_transport.load_http_config()["port"] == 7400

    # A route that was never ours is still refused.
    endpoint.update(route="http://127.0.0.1:9999")
    assert "already serves" in tailscale.install(Path("/x/notesctl"), port=7401)["error"]
    assert endpoint["route"] == "http://127.0.0.1:9999"


def test_remove_withdraws_only_its_own_mount(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    monkeypatch.setattr(http_transport, "load_http_config", lambda path=None: {"port": 7363, "token": "tok", "tailscale": {"hostname": "m.ts.net"}})
    saved: list = []
    monkeypatch.setattr(tailscale, "save_http_config", lambda config, path=None: saved.append(config))
    monkeypatch.setattr(tailscale, "load_http_config", http_transport.load_http_config)
    monkeypatch.setattr(tailscale, "remove_http_agent", lambda: {"ok": True, "removed": True})
    monkeypatch.setattr(tailnet, "tailscale_path", lambda: Path("/opt/tailscale"))
    monkeypatch.setattr(tailnet, "mount_target", lambda path, **_: "http://127.0.0.1:9999")
    monkeypatch.setattr(tailnet, "withdraw_path", lambda *, path, https_port: calls.append((path, https_port)))
    result = tailscale.remove()
    assert result["ok"] and calls == [], "a mount that points elsewhere is left alone"
    assert "tailscale" not in saved[-1]
    monkeypatch.setattr(tailnet, "mount_target", lambda path, **_: None if calls else "http://127.0.0.1:7363")
    tailscale.remove()
    assert calls == [("/notesctl", 443)]


@pytest.fixture
def serve(endpoint, monkeypatch: pytest.MonkeyPatch):
    """The connected endpoint again, with a stand-in that keeps a route table per HTTPS port."""

    state = {"routes": {443: "http://127.0.0.1:7363"}, "funnel": {}, "log": [], "sticky": set(), "refuses": set(), "others": {}}

    def run(argv, **kwargs):
        if "status" in argv:
            web = {f"mac.example.ts.net:{port}": {"Handlers": {"/notesctl": {"Proxy": target}}} for port, target in state["routes"].items()}
            web |= state["others"]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"Web": web, "AllowFunnel": state["funnel"]}), "")
        port = int(next(item for item in argv if item.startswith("--https=")).removeprefix("--https="))
        if port in state["refuses"]:
            return subprocess.CompletedProcess(argv, 1, "", "serve failed")
        state["log"].append((port, argv[-1]))
        if argv[-1] != "off":
            state["routes"][port] = argv[-1]
        elif port not in state["sticky"]:
            state["routes"].pop(port, None)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tailnet.subprocess, "run", run)
    monkeypatch.setattr(tailscale, "http_agent_status", lambda: {"running": True})
    monkeypatch.setattr(tailscale.time, "sleep", lambda seconds: None)
    return state


def test_https_port_moves_our_route_and_is_remembered(serve) -> None:
    target = "http://127.0.0.1:7363"
    result = tailscale.install(Path("/x/notesctl"), new_https_port=8443)
    assert result["ok"] is True and result["url"] == "https://mac.example.ts.net:8443/notesctl"
    assert serve["log"] == [(8443, target), (443, "off")], "the new address works before the old one goes"
    assert serve["routes"] == {8443: target}

    # An install without the option, as an upgrade or a repair runs it, keeps the port.
    assert tailscale.install(Path("/x/notesctl"))["ok"] is True
    assert serve["routes"] == {8443: target}
    view = tailscale.overview()
    assert view["httpsPort"] == 8443 and view["active"] is True
    assert tailscale.state_text(view) == "serving at https://mac.example.ts.net:8443/notesctl"

    # Another program's /notesctl on 443 stays when ours goes.
    serve["routes"][443] = "http://127.0.0.1:9999"
    assert tailscale.remove()["ok"] is True
    assert serve["routes"] == {443: "http://127.0.0.1:9999"}
    assert tailscale.https_port(http_transport.load_http_config()) == 443


def test_a_failed_https_port_change_keeps_the_old_address(serve, monkeypatch) -> None:
    before = http_transport.load_http_config()

    def refused(port: int) -> str:
        result = tailscale.install(Path("/x/notesctl"), new_https_port=port)
        assert result["ok"] is False
        assert serve["routes"].get(443) == "http://127.0.0.1:7363"
        config = http_transport.load_http_config()
        assert tailscale.https_port(config) == 443 and config["token"] == before["token"]
        return result["error"]

    serve["refuses"] = {8443}
    assert "serve failed" in refused(8443)
    serve["routes"][8444] = "http://127.0.0.1:9999"
    assert "already serves" in refused(8444)
    assert serve["routes"][8444] == "http://127.0.0.1:9999"
    serve["funnel"] = {"mac.example.ts.net:10000": True}
    assert "Funnel makes port 10000 public" in refused(10000)
    assert "template editor" in refused(9392)
    assert "paragraph links" in refused(9390)
    # The template editor published by hand, and a page someone else serves at our path.
    serve["others"] = {
        "mac.example.ts.net:9500": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:58877"}}},
        "mac.example.ts.net:9501": {"Handlers": {"/notesctl": {"Text": "another app"}}},
        # Tailscale keeps a folder with a slash at the end.
        "mac.example.ts.net:9502": {"Handlers": {"/notesctl/": {"Path": "/Users/me/Shared"}}},
    }
    assert "already serves http://127.0.0.1:58877" in refused(9500)
    assert "already serves static text" in refused(9501)
    assert "already serves files from /Users/me/Shared" in refused(9502)
    monkeypatch.setattr(tailscale, "http_health", lambda config: {"ok": False})
    assert "stays on port 443" in refused(8445)
    assert 8445 not in serve["routes"]

    def another_program_takes_the_route(config):
        serve["routes"][8446] = "http://127.0.0.1:9999"
        return {"ok": True}

    monkeypatch.setattr(tailscale, "http_health", another_program_takes_the_route)
    assert "stays on port 443" in refused(8446)
    assert serve["routes"][8446] == "http://127.0.0.1:9999"


def test_an_unconfirmed_removal_of_the_old_port_is_reported(serve) -> None:
    serve["sticky"] = {443}
    result = tailscale.install(Path("/x/notesctl"), new_https_port=8443)
    assert result["ok"] is False and "tailscale serve --https=443 --set-path=/notesctl off" in result["error"]
    assert tailscale.https_port(http_transport.load_http_config()) == 8443


def test_https_port_needs_the_tailscale_client_and_a_real_port(serve, capsys, monkeypatch, tmp_path) -> None:
    launcher = tmp_path / "notesctl"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setenv("NOTESCTL_MCP_LAUNCHER", str(launcher))
    assert main(["mcp", "install", "codex", "--https-port", "8443", "--yes", "--json"]) == 2
    assert "mcp install tailscale --https-port" in json.loads(capsys.readouterr().out)["message"]
    for value in ("0", "65536", "x"):
        with pytest.raises(SystemExit):
            main(["mcp", "install", "tailscale", "--https-port", value])
    assert main(["mcp", "install", "tailscale", "--https-port", "8443", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["clients"][0]["httpsPort"] == 8443


def test_the_editor_refuses_the_endpoint_port(serve, capsys) -> None:
    assert tailscale.install(Path("/x/notesctl"), new_https_port=8443)["ok"] is True
    for argv in (["config", "set", "tailnet.editor-port", "8443"], ["template", "editor", "--tailnet", "--tailnet-port", "8443"]):
        assert main(argv) == 1
        assert "MCP endpoint" in capsys.readouterr().err
    assert preferences.get("tailnet.editor-port") == 9392
