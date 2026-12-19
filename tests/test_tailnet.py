import json
import subprocess

import pytest

from notesctl import tailnet

# conftest.py replaces this function in every test, so keep the real one.
real_tailscale_path = tailnet.tailscale_path


def fake_tailscale(monkeypatch, tmp_path, *, stdout="", returncode=0):
    """Point the tailnet module at a fake binary and record its argv."""

    binary = tmp_path / "tailscale"
    binary.touch()
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        payload = stdout(command) if callable(stdout) else stdout
        return subprocess.CompletedProcess(command, returncode, payload, "")

    monkeypatch.setattr(tailnet, "tailscale_path", lambda: binary)
    monkeypatch.setattr(tailnet.subprocess, "run", run)
    return calls


SERVE_STATUS = {
    "TCP": {"9390": {"HTTPS": True}, "443": {"HTTPS": True}},
    "Web": {
        "mac.example.ts.net:9390": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9391"}}},
        "mac.example.ts.net": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3773"}}},
    },
}


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"Self": []},
        {"Self": {"DNSName": []}, "BackendState": "Running"},
        {"Self": {"DNSName": "mac.example", "Online": []}, "BackendState": "Running"},
        {"Self": {"DNSName": "mac.example"}, "BackendState": []},
    ],
)
def test_tailscale_status_rejects_malformed_tool_shapes(tmp_path, monkeypatch, payload):
    fake_tailscale(monkeypatch, tmp_path, stdout=json.dumps(payload))

    result = tailnet.tailscale_status()

    assert result["installed"] is True
    assert result["ready"] is False
    assert result["state"] == "needs_sign_in"


def test_tailscale_status_accepts_the_expected_tool_shape(tmp_path, monkeypatch):
    fake_tailscale(
        monkeypatch,
        tmp_path,
        stdout=json.dumps(
            {
                "Self": {"DNSName": "mac.example.ts.net.", "Online": True},
                "BackendState": "Running",
            }
        ),
    )

    result = tailnet.tailscale_status()

    assert result["ready"] is True
    assert result["dnsName"] == "mac.example.ts.net"
    assert result["backendState"] == "Running"
    assert result["online"] is True


def test_status_reports_a_missing_binary_without_running_anything(monkeypatch):
    monkeypatch.setattr(tailnet, "tailscale_path", lambda: None)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("no tailscale binary means no subprocess")

    monkeypatch.setattr(tailnet.subprocess, "run", forbidden)

    result = tailnet.tailscale_status()

    assert result == {
        "installed": False,
        "ready": False,
        "state": "not_installed",
        "downloadUrl": tailnet.TAILSCALE_DOWNLOAD_URL,
    }


def test_serve_routes_maps_ports_including_the_implicit_443(tmp_path, monkeypatch):
    fake_tailscale(monkeypatch, tmp_path, stdout=json.dumps(SERVE_STATUS))

    assert tailnet.serve_routes() == {
        9390: "http://127.0.0.1:9391",
        443: "http://127.0.0.1:3773",
    }
    assert tailnet.route_target(9390) == "http://127.0.0.1:9391"
    assert tailnet.route_target(9392) is None


def test_publish_sends_a_background_tailnet_only_route(tmp_path, monkeypatch):
    calls = fake_tailscale(monkeypatch, tmp_path, stdout=json.dumps(SERVE_STATUS))

    tailnet.publish(https_port=9392, target="http://127.0.0.1:9393")

    published = calls[-1]
    assert published[1:] == ["serve", "--bg", "--yes", "--https=9392", "http://127.0.0.1:9393"]
    assert "funnel" not in " ".join(published).lower()


def test_publish_refuses_to_steal_a_port_another_service_owns(tmp_path, monkeypatch):
    fake_tailscale(monkeypatch, tmp_path, stdout=json.dumps(SERVE_STATUS))

    with pytest.raises(tailnet.TailnetError, match="already serves"):
        tailnet.publish(https_port=9390, target="http://127.0.0.1:9393")


def test_publish_is_idempotent_for_the_same_target(tmp_path, monkeypatch):
    calls = fake_tailscale(monkeypatch, tmp_path, stdout=json.dumps(SERVE_STATUS))

    tailnet.publish(https_port=9390, target="http://127.0.0.1:9391")

    assert calls[-1][1:4] == ["serve", "--bg", "--yes"]


@pytest.mark.parametrize(
    "target",
    [
        "https://example.com",
        "http://192.168.1.10:9393",
        "http://evil.test:9393",
        "file:///etc/passwd",
    ],
)
def test_publish_only_ever_exposes_loopback(tmp_path, monkeypatch, target):
    fake_tailscale(monkeypatch, tmp_path, stdout=json.dumps(SERVE_STATUS))

    with pytest.raises(tailnet.TailnetError, match="non-loopback"):
        tailnet.publish(https_port=9392, target=target)


def test_publish_reports_a_tailscale_failure(tmp_path, monkeypatch):
    binary = tmp_path / "tailscale"
    binary.touch()

    def run(command, **_kwargs):
        if "status" in command:
            return subprocess.CompletedProcess(command, 0, "{}", "")
        return subprocess.CompletedProcess(command, 1, "boom", "")

    monkeypatch.setattr(tailnet, "tailscale_path", lambda: binary)
    monkeypatch.setattr(tailnet.subprocess, "run", run)

    with pytest.raises(tailnet.TailnetError, match="could not configure"):
        tailnet.publish(https_port=9392, target="http://127.0.0.1:9393")


@pytest.mark.parametrize("serve_status", ["publish", "publish_path"])
def test_publish_refuses_when_serve_status_cannot_be_read(
    tmp_path, monkeypatch, serve_status
):
    # A failed status says nothing about the port; `serve --bg` would replace
    # whatever the user already publishes there.
    calls = fake_tailscale(monkeypatch, tmp_path, stdout="", returncode=1)

    with pytest.raises(tailnet.TailnetError, match="Serve status"):
        if serve_status == "publish":
            tailnet.publish(https_port=9392, target="http://127.0.0.1:9393")
        else:
            tailnet.publish_path(path="/notesctl", target="http://127.0.0.1:7363")

    assert all("--bg" not in call for call in calls)


def test_publish_treats_an_empty_serve_config_as_free(tmp_path, monkeypatch):
    calls = fake_tailscale(
        monkeypatch,
        tmp_path,
        stdout=lambda command: "null\n" if "status" in command else "",
    )

    tailnet.publish(https_port=9392, target="http://127.0.0.1:9393")

    assert calls[-1][1:3] == ["serve", "--bg"]


def test_publish_without_tailscale_names_the_download(monkeypatch):
    monkeypatch.setattr(tailnet, "tailscale_path", lambda: None)

    with pytest.raises(tailnet.TailnetError, match="tailscale.com/download"):
        tailnet.publish(https_port=9392, target="http://127.0.0.1:9393")


def test_withdraw_turns_the_port_off_and_never_raises(tmp_path, monkeypatch):
    calls = fake_tailscale(monkeypatch, tmp_path)

    tailnet.withdraw(https_port=9392)

    # Without --set-path=/, `off` would remove every handler on the port.
    assert calls[-1][1:] == ["serve", "--yes", "--https=9392", "--set-path=/", "off"]

    monkeypatch.setattr(tailnet, "tailscale_path", lambda: None)
    tailnet.withdraw(https_port=9392)
    tailnet.withdraw(https_port=0)


def _serve_status_on_9390(web_handlers=None, tcp=None):
    payload = {"TCP": {"9390": tcp or {"HTTPS": True}}}
    if web_handlers is not None:
        payload["Web"] = {"mac.example.ts.net:9390": {"Handlers": web_handlers}}
    return json.dumps(payload)


@pytest.mark.parametrize(
    ("web_handlers", "tcp", "described", "clear"),
    [
        ({"/": {"Path": "/x"}}, None, "files from /x", "--https=9390"),
        ({"/": {"Text": "hello"}}, None, "static text", "--https=9390"),
        ({"/": {"Redirect": "https://example.com"}}, None, "another Serve handler", "--https=9390"),
        (None, {"TCPForward": "127.0.0.1:5432"}, "a TCP forward to 127.0.0.1:5432", "--tcp=9390"),
    ],
)
def test_publish_refuses_a_port_with_a_non_proxy_route(
    tmp_path, monkeypatch, web_handlers, tcp, described, clear
):
    calls = fake_tailscale(
        monkeypatch, tmp_path, stdout=_serve_status_on_9390(web_handlers, tcp)
    )

    assert tailnet.route_target(9390) == described
    with pytest.raises(tailnet.TailnetError, match="already serves") as refused:
        tailnet.publish(https_port=9390, target="http://127.0.0.1:9391")

    assert described in str(refused.value)
    assert f"'tailscale serve {clear} off'" in str(refused.value)
    assert all("--bg" not in call for call in calls)


def test_a_sibling_path_mount_leaves_the_root_route_free(tmp_path, monkeypatch):
    calls = fake_tailscale(
        monkeypatch,
        tmp_path,
        stdout=_serve_status_on_9390({"/other": {"Proxy": "http://127.0.0.1:7000"}}),
    )

    tailnet.publish(https_port=9390, target="http://127.0.0.1:9391")

    assert calls[-1][1:] == ["serve", "--bg", "--yes", "--https=9390", "http://127.0.0.1:9391"]


@pytest.mark.parametrize(
    ("web_handlers", "withdrawn"),
    [
        ({"/": {"Proxy": "http://127.0.0.1:9391/"}}, True),
        ({"/": {"Proxy": "http://127.0.0.1:8080"}}, False),
        ({"/": {"Path": "/x"}}, False),
        ({"/other": {"Proxy": "http://127.0.0.1:9391"}}, False),
        (None, False),
    ],
)
def test_withdraw_owned_removes_only_its_own_root_route(
    tmp_path, monkeypatch, web_handlers, withdrawn
):
    calls = fake_tailscale(monkeypatch, tmp_path, stdout=_serve_status_on_9390(web_handlers))

    assert (
        tailnet.withdraw_owned(https_port=9390, target="http://127.0.0.1:9391")
        is withdrawn
    )

    offs = [call[1:] for call in calls if call[-1] == "off"]
    assert offs == ([["serve", "--yes", "--https=9390", "--set-path=/", "off"]] if withdrawn else [])


def test_withdraw_owned_never_raises(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("an invalid port or missing tailscale runs nothing")

    monkeypatch.setattr(tailnet.subprocess, "run", forbidden)

    assert tailnet.withdraw_owned(https_port=0, target="http://127.0.0.1:9391") is False
    assert tailnet.withdraw_owned(https_port=9390, target="http://127.0.0.1:9391") is False


def test_oversized_tool_output_is_ignored(tmp_path, monkeypatch):
    fake_tailscale(monkeypatch, tmp_path, stdout="x" * (tailnet.STATUS_LIMIT + 1))

    assert tailnet.serve_routes() == {}


@pytest.mark.parametrize("port", [0, -1, 65536, "9392", None, True])
def test_invalid_ports_are_rejected_before_any_command(port):
    with pytest.raises(tailnet.TailnetError):
        tailnet.route_target(port)


def test_base_url_drops_the_trailing_dns_dot():
    assert tailnet.base_url("mac.example.ts.net.", 9392) == "https://mac.example.ts.net:9392"


def test_a_flapping_online_flag_does_not_block_a_running_node(tmp_path, monkeypatch):
    """`Self.Online` goes false on nodes that are demonstrably serving."""

    fake_tailscale(
        monkeypatch,
        tmp_path,
        stdout=json.dumps(
            {
                "Self": {"DNSName": "mac.example.ts.net.", "Online": False},
                "BackendState": "Running",
            }
        ),
    )

    result = tailnet.tailscale_status()

    assert result["ready"] is True
    assert result["online"] is False
    assert result["dnsName"] == "mac.example.ts.net"


@pytest.mark.parametrize(
    "payload",
    [
        {"Self": {"DNSName": "mac.example"}, "BackendState": "NeedsLogin"},
        {"Self": {"DNSName": "mac.example"}, "BackendState": "Stopped"},
        {"Self": {"DNSName": ""}, "BackendState": "Running"},
        {"BackendState": "Running"},
    ],
)
def test_a_signed_out_or_nameless_node_is_not_ready(tmp_path, monkeypatch, payload):
    fake_tailscale(monkeypatch, tmp_path, stdout=json.dumps(payload))

    assert tailnet.tailscale_status()["ready"] is False


def test_an_unreadable_bin_folder_is_not_an_error(tmp_path, monkeypatch):
    """Some Macs keep /usr/local/bin closed to the user; Path.is_file() raises there."""

    monkeypatch.delenv("NOTESCTL_TAILSCALE_PATH", raising=False)
    monkeypatch.setattr(tailnet.shutil, "which", lambda _name: None)
    closed = tmp_path / "closed"
    closed.mkdir()
    monkeypatch.setattr(tailnet, "Path", lambda _path: closed / "tailscale")
    closed.chmod(0)
    try:
        assert real_tailscale_path() is None
    finally:
        closed.chmod(0o755)
