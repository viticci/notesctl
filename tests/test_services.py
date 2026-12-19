import json
import plistlib
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from notesctl import preferences, services, tailnet, template_editor


ROOT = Path(__file__).resolve().parents[1]
# conftest pins tailnet.tailscale_path to None for each test; keep the real one.
REAL_TAILSCALE_PATH = tailnet.tailscale_path
EDITOR_TARGET = f"http://127.0.0.1:{template_editor.DEFAULT_SERVICE_PORT}"
READY = {"installed": True, "ready": True, "state": "ready", "dnsName": "mac.example.ts.net"}


@pytest.fixture
def service_env(tmp_path, monkeypatch):
    """A fully stubbed environment: no launchd, no Tailscale, no network."""

    support = tmp_path / "support"
    monkeypatch.setenv("NOTESCTL_EDITOR_SUPPORT_DIR", str(support))
    monkeypatch.setenv("NOTESCTL_EDITOR_ACTIVE_MARKER", str(support / "editor-active"))
    monkeypatch.setenv("NOTESCTL_EDITOR_LAUNCH_AGENT", str(tmp_path / "editor.plist"))
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(tmp_path / "preferences.json"))

    state = {
        "published": {},
        "bootstrapped": [],
        "booted_out": [],
        "loaded": False,
        "foreign": None,
        "healthy": False,
        "resolver": {"available": False},
        "resolver_enabled": 0,
    }

    monkeypatch.setattr(services.tailnet, "tailscale_status", lambda: dict(READY))
    monkeypatch.setattr(
        services.tailnet,
        "publish",
        lambda *, https_port, target: state["published"].__setitem__(https_port, target),
    )
    monkeypatch.setattr(
        services.tailnet,
        "withdraw",
        lambda *, https_port: state["published"].pop(https_port, None),
    )
    monkeypatch.setattr(
        services.tailnet, "route_target", lambda port: state["published"].get(port)
    )

    def bootstrap(label, plist):
        state["bootstrapped"].append(label)
        state["loaded"] = True
        state["healthy"] = True

    monkeypatch.setattr(services.launch_agents, "bootstrap", bootstrap)
    monkeypatch.setattr(
        services.launch_agents,
        "bootout",
        lambda label: (state["booted_out"].append(label), state.update(loaded=False, healthy=False)),
    )
    monkeypatch.setattr(services.launch_agents, "is_loaded", lambda label, plist: state["loaded"])
    monkeypatch.setattr(services.launch_agents, "foreign_record", lambda label, plist: state["foreign"])
    monkeypatch.setattr(services, "_health", lambda *_args, **_kwargs: state["healthy"])
    monkeypatch.setattr(services.resilient_links, "status", lambda: dict(state["resolver"]))

    def enable_resolver():
        state["resolver_enabled"] += 1
        state["resolver"] = {"available": True}
        return state["resolver"]

    monkeypatch.setattr(services.resilient_links, "enable", enable_resolver)
    return state


def test_enable_editor_publishes_the_preferred_port_to_loopback(service_env):
    result = services.enable_editor()

    assert result["status"] == "enabled"
    assert result["available"] is True
    assert service_env["published"] == {9392: EDITOR_TARGET}
    assert service_env["bootstrapped"] == [services.EDITOR_LABEL]
    assert template_editor.active_marker_path().is_file()
    assert template_editor.token_path().stat().st_mode & 0o777 == 0o600


def test_enable_editor_honours_a_custom_port(service_env):
    preferences.set_value(preferences.TAILNET_EDITOR_PORT, 9500)

    result = services.enable_editor()

    assert service_env["published"] == {9500: EDITOR_TARGET}
    assert result["origin"] == "https://mac.example.ts.net:9500"


def test_enable_editor_rolls_back_when_the_service_never_answers(service_env, monkeypatch):
    monkeypatch.setattr(services, "READY_TIMEOUT", 0.1)
    monkeypatch.setattr(services, "_health", lambda *_args, **_kwargs: False)

    with pytest.raises(services.ServiceError, match="did not become ready"):
        services.enable_editor()

    assert service_env["published"] == {}
    assert not template_editor.active_marker_path().exists()
    assert services.EDITOR_LABEL in service_env["booted_out"]


def test_enable_editor_rolls_back_when_the_tailnet_route_fails(service_env, monkeypatch):
    def refuse(**_kwargs):
        raise services.tailnet.TailnetError("port 9392 already serves something else")

    monkeypatch.setattr(services.tailnet, "publish", refuse)

    with pytest.raises(services.ServiceError, match="already serves"):
        services.enable_editor()

    assert not template_editor.active_marker_path().exists()


def test_enable_editor_requires_a_signed_in_tailscale(service_env, monkeypatch):
    monkeypatch.setattr(
        services.tailnet, "tailscale_status", lambda: {"installed": True, "ready": False}
    )

    with pytest.raises(services.ServiceError, match="sign in"):
        services.enable_editor()

    assert not template_editor.active_marker_path().exists()


def test_enable_editor_without_tailscale_points_at_the_download(service_env, monkeypatch):
    monkeypatch.setattr(services.tailnet, "tailscale_status", lambda: {"installed": False})

    with pytest.raises(services.ServiceError, match="tailscale.com/download"):
        services.enable_editor()


def test_disable_editor_removes_the_marker_and_the_route(service_env):
    services.enable_editor()

    services.disable_editor()

    assert service_env["published"] == {}
    assert not template_editor.active_marker_path().exists()
    assert services.EDITOR_LABEL in service_env["booted_out"]


def test_disable_editor_deletes_its_token_so_the_next_start_mints_a_new_one(service_env):
    services.enable_editor()
    old_token = template_editor.service_token(create=False)

    services.disable_editor()

    assert template_editor.service_token(create=False) is None
    services.enable_editor()
    assert template_editor.service_token(create=False) not in {None, old_token}


def test_disable_editor_leaves_another_installations_editor_alone(service_env):
    # launchd's editor job runs another plist, such as the installed one when
    # NOTESCTL_EDITOR_LAUNCH_AGENT points at a scratch path. The marker that job
    # watches and its route are that installation's, not this one's.
    marker = template_editor.active_marker_path()
    services.launch_agents.write_marker(marker, True)
    service_env["published"][9392] = EDITOR_TARGET
    service_env["foreign"] = f'path = /elsewhere/editor.plist\n"{marker}" => true\n'

    token = template_editor.service_token()

    result = services.disable_editor()

    assert result["status"] == "unchanged"
    assert template_editor.service_token(create=False) == token
    assert marker.exists()
    assert service_env["published"] == {9392: EDITOR_TARGET}
    assert service_env["booted_out"] == []


def test_disable_editor_still_clears_its_own_marker_beside_another_installation(service_env):
    marker = template_editor.active_marker_path()
    services.launch_agents.write_marker(marker, True)
    service_env["foreign"] = 'path = /elsewhere/editor.plist\n"/elsewhere/editor-active" => true\n'

    services.disable_editor()

    assert not marker.exists()
    assert service_env["booted_out"] == []


def test_disable_editor_can_withdraw_a_previous_port(service_env):
    services.enable_editor()
    service_env["published"][9392] = EDITOR_TARGET

    services.disable_editor(https_port=9392)

    assert service_env["published"] == {}


def test_auto_serve_off_stops_the_editor_and_leaves_the_resolver_alone(service_env):
    services.enable_editor()
    service_env["resolver"] = {"available": True}

    result = services.apply_preferences()

    assert result["autoServe"] is False
    assert result["editor"]["available"] is False
    assert result["resolver"]["action"] == "unchanged"
    assert service_env["resolver"] == {"available": True}


def test_auto_serve_on_starts_both_services(service_env):
    preferences.set_value(preferences.TAILNET_AUTO_SERVE, True)
    service_env["resolver"] = {
        "available": False,
        "tailscale": {"ready": True},
        "capabilityHost": {"ready": True},
        "linkService": {"available": True, "unprivileged": True},
        "launchAgent": {"installed": True},
    }

    result = services.apply_preferences()

    assert result["status"] == "ok"
    assert result["editor"]["available"] is True
    assert result["resolver"] == {"action": "started", "available": True}
    assert service_env["resolver_enabled"] == 1


def test_applying_twice_does_not_restart_a_healthy_editor(service_env):
    preferences.set_value(preferences.TAILNET_AUTO_SERVE, True)
    services.apply_preferences()
    first = list(service_env["bootstrapped"])

    result = services.apply_preferences()

    assert result["editor"]["status"] == "already_running"
    assert service_env["bootstrapped"] == first


def test_auto_serve_waits_when_tailscale_is_not_ready(service_env, monkeypatch):
    preferences.set_value(preferences.TAILNET_AUTO_SERVE, True)
    monkeypatch.setattr(services.tailnet, "tailscale_status", lambda: {"installed": True, "ready": False})

    result = services.apply_preferences()

    assert result["status"] == "waiting"
    assert result["editor"]["reason"] == "tailscale_not_ready"
    assert service_env["bootstrapped"] == []


@pytest.mark.parametrize(
    "resolver_state, reason",
    [
        ({"available": False, "tailscale": {"ready": False}}, "tailscale_not_ready"),
        (
            {
                "available": False,
                "tailscale": {"ready": True},
                "capabilityHost": {"ready": False},
            },
            "capability_host_unavailable",
        ),
        (
            {
                "available": False,
                "tailscale": {"ready": True},
                "capabilityHost": {"ready": True},
                "linkService": {"available": False, "unprivileged": True},
            },
            "link_service_unavailable",
        ),
        (
            {
                "available": False,
                "tailscale": {"ready": True},
                "capabilityHost": {"ready": True},
                "linkService": {"available": True, "unprivileged": True},
                "launchAgent": {"installed": False},
            },
            "launch_agent_missing",
        ),
    ],
)
def test_a_blocked_resolver_is_reported_not_raised(service_env, resolver_state, reason):
    service_env["resolver"] = resolver_state

    result = services.ensure_resolver()

    assert result == {"action": "blocked", "available": False, "reason": reason}
    assert service_env["resolver_enabled"] == 0


def test_a_running_resolver_is_left_untouched(service_env):
    service_env["resolver"] = {"available": True}

    assert services.ensure_resolver()["action"] == "already_running"
    assert service_env["resolver_enabled"] == 0


def test_a_failing_resolver_enable_is_reported_not_raised(service_env, monkeypatch):
    service_env["resolver"] = {
        "available": False,
        "tailscale": {"ready": True},
        "capabilityHost": {"ready": True},
        "linkService": {"available": True, "unprivileged": True},
        "launchAgent": {"installed": True},
    }

    def fail():
        raise services.ParagraphLinkError("the resolver did not become ready")

    monkeypatch.setattr(services.resilient_links, "enable", fail)

    result = services.ensure_resolver()

    assert result["action"] == "failed"
    assert "did not become ready" in result["reason"]


def test_service_url_carries_the_token_for_an_available_service(service_env):
    services.enable_editor()
    url = services.editor_service_url()

    assert url.startswith("https://mac.example.ts.net:9392/#token=")
    assert template_editor.service_token(create=False) in url
    assert services.editor_service_url("editorial").startswith(
        "https://mac.example.ts.net:9392/?template=editorial#token="
    )


def test_service_url_rejects_a_stale_token_when_the_service_is_stopped(
    service_env, monkeypatch
):
    services.enable_editor()
    services.disable_editor()
    monkeypatch.setattr(
        template_editor,
        "service_token",
        lambda **_kwargs: pytest.fail("token lookup must follow the availability check"),
    )

    with pytest.raises(
        services.ServiceError,
        match=r"service is unavailable; enable it with notesctl config set tailnet\.auto-serve true",
    ):
        services.editor_service_url()


def test_service_url_reports_a_missing_tailnet_name(service_env, monkeypatch):
    services.enable_editor()
    monkeypatch.setattr(services.tailnet, "tailscale_status", lambda: {"ready": False, "dnsName": None})

    with pytest.raises(services.ServiceError, match="no tailnet URL"):
        services.editor_service_url()


def test_service_url_reports_a_missing_stored_token(service_env):
    services.enable_editor()
    template_editor.token_path().unlink()

    with pytest.raises(services.ServiceError, match="no stored token"):
        services.editor_service_url()


def test_status_reports_both_services_without_changing_them(service_env):
    result = services.status()

    assert result["preferences"] == preferences.read()
    assert result["editor"]["available"] is False
    assert result["editor"]["loopbackPort"] == template_editor.DEFAULT_SERVICE_PORT
    assert service_env["bootstrapped"] == []
    assert service_env["published"] == {}


def test_disabling_never_removes_another_services_route(service_env):
    """`config set` must not delete a Serve route NotesCTL does not own."""

    service_env["published"][9392] = "http://127.0.0.1:8080"

    services.disable_editor()

    assert service_env["published"] == {9392: "http://127.0.0.1:8080"}


def test_applying_an_off_preference_leaves_a_foreign_route_alone(service_env):
    service_env["published"][9392] = "http://127.0.0.1:8080"

    services.apply_preferences()

    assert service_env["published"] == {9392: "http://127.0.0.1:8080"}


def test_disabling_removes_our_own_route(service_env):
    services.enable_editor()
    assert service_env["published"] == {9392: EDITOR_TARGET}

    services.disable_editor()

    assert service_env["published"] == {}


# A foreign "/" route on the resolver's port 9390, and NotesCTL's editor "/"
# route next to another tool's /other mount on a custom editor port.
SHARED_SERVE_STATUS = {
    "TCP": {"9390": {"HTTPS": True}, "9450": {"HTTPS": True}},
    "Web": {
        "mac.example.ts.net:9390": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8080"}}},
        "mac.example.ts.net:9450": {
            "Handlers": {
                "/": {"Proxy": EDITOR_TARGET},
                "/other": {"Proxy": "http://127.0.0.1:7000"},
            }
        },
    },
}


def _tailscale_off_the_path(directory):
    """A fake tailscale CLI that only NOTESCTL_TAILSCALE_PATH can reach."""

    directory.mkdir(parents=True)
    log = directory / "calls.log"
    script = directory / "tailscale-cli"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
        'if [ "$*" = "serve status --json" ]; then\n'
        f"  printf '%s\\n' {shlex.quote(json.dumps(SHARED_SERVE_STATUS))}\n"
        "fi\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log


def _withdrawals(log):
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [call for call in calls if call.endswith(" off")]


def test_withdraw_owned_routes_removes_only_notesctl_root_routes(tmp_path, monkeypatch):
    script, log = _tailscale_off_the_path(tmp_path / "elsewhere")
    monkeypatch.setattr(tailnet, "tailscale_path", REAL_TAILSCALE_PATH)
    monkeypatch.setenv("NOTESCTL_TAILSCALE_PATH", str(script))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    preferences.set_value(preferences.TAILNET_EDITOR_PORT, 9450)

    assert services.withdraw_owned_routes() == {"resolver": False, "editor": True}

    assert _withdrawals(log) == ["serve --yes --https=9450 --set-path=/ off"]


def test_uninstall_withdraws_only_notesctl_routes_before_removing_the_package(tmp_path):
    prefix = tmp_path / "home"
    lib_dir = prefix / ".local" / "share" / "notesctl"
    shutil.copytree(
        ROOT / "notesctl",
        lib_dir / "notesctl",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    runtime_python = lib_dir / "runtime" / "bin" / "python3"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.symlink_to(sys.executable)
    support = prefix / "Library" / "Application Support" / "NotesCTL"
    support.mkdir(parents=True)
    (support / "preferences.json").write_text(
        json.dumps(
            {"version": preferences.PREFERENCES_VERSION, preferences.TAILNET_EDITOR_PORT: 9450}
        ),
        encoding="utf-8",
    )
    workspace = support / "desktop"
    workspace.mkdir()
    for name in ("settings.json", "operations.json", "searches.json"):
        (workspace / name).write_text("{}", encoding="utf-8")
    script, log = _tailscale_off_the_path(tmp_path / "elsewhere")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    launchctl = fake_bin / "launchctl"
    launchctl.write_text('#!/bin/sh\n[ "$1" = print ] && exit 1\nexit 0\n', encoding="utf-8")
    launchctl.chmod(0o755)

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "uninstall.sh")],
        env={
            "HOME": str(prefix),
            "PREFIX": str(prefix),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "NOTESCTL_TAILSCALE_PATH": str(script),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert _withdrawals(log) == ["serve --yes --https=9450 --set-path=/ off"]
    assert not (lib_dir / "notesctl").exists()
    assert not (support / "preferences.json").exists()
    assert [path.name for path in workspace.iterdir()] == ["searches.json"]  # change results hold note text


@pytest.mark.parametrize("damage", ["truncated", "bad-integer", "unknown-encoding"])
def test_editor_status_reports_a_damaged_launch_agent_as_not_loaded(
    tmp_path, monkeypatch, damage
):
    complete = plistlib.dumps(
        {"Label": services.EDITOR_LABEL, "ProgramArguments": ["/bin/true"]}
    )
    damaged = {
        "truncated": complete[: complete.index(b"</string>") + len(b"</string>")],
        "bad-integer": complete.replace(
            b"<dict>", b"<dict><key>ThrottleInterval</key><integer>soon</integer>", 1
        ),
        "unknown-encoding": complete.replace(b'encoding="UTF-8"', b'encoding="UTh-8"', 1),
    }[damage]
    agent = tmp_path / "editor.plist"
    agent.write_bytes(damaged)
    monkeypatch.setenv("NOTESCTL_EDITOR_LAUNCH_AGENT", str(agent))
    monkeypatch.setenv("NOTESCTL_EDITOR_ACTIVE_MARKER", str(tmp_path / "editor-active"))
    monkeypatch.setattr(services, "_health", lambda *_args, **_kwargs: False)

    status = services.editor_status()

    assert status["launchAgent"] == {"path": str(agent), "installed": True, "loaded": False}
    assert status["available"] is False


def test_editor_health_treats_a_non_http_listener_as_not_ready():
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
        assert services._health(f"http://127.0.0.1:{port}/health") is False
        thread.join(timeout=5)
