import json
from pathlib import Path

from notesctl import cli
from notesctl import permissions

ROOT = Path(__file__).parents[1]


def test_core_permission_target_is_stable_capability_host(tmp_path, monkeypatch):
    monkeypatch.setattr(
        permissions,
        "capability_host_app_path",
        lambda: tmp_path / "NotesCTL Capability Host.app",
    )

    targets = permissions._target_specs()

    assert [target[0] for target in targets] == ["NotesCTL Capability Host"]
    assert targets[0][1].endswith("NotesCTL Capability Host.app")


def test_onboard_launches_complete_permission_flow(tmp_path, monkeypatch, capsys):
    launcher = tmp_path / "notesctl"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setenv("NOTESCTL_MCP_LAUNCHER", str(launcher))
    monkeypatch.setattr(
        permissions,
        "open_full_disk_access",
        lambda **_: {"status": "ok", "opened": "notesctl-permissions", "targets": ["handler"]},
    )

    rc = cli.main(["onboard", "--json"])

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["targets"] == ["handler"]


def test_url_handler_source_has_complete_permission_probes():
    source = (ROOT / "notesctl-url-handler.swift").read_text(encoding="utf-8")

    assert '"--probe-full-disk-access"' in source
    assert "FileHandle(forReadingFrom: store)" in source
    assert '"--request-automation"' in source
    assert '"--request-speech-recognition"' in source
    assert "AEDeterminePermissionToAutomateTarget" in source
    assert "SFSpeechRecognizer.requestAuthorization" in source


def test_setup_window_asks_the_host_through_the_cli_and_never_reads_notes():
    source = (ROOT / "notesctl-permissions.swift").read_text(encoding="utf-8")

    # Every request runs the installed notesctl with the host forced, so macOS
    # attributes each grant to NotesCTL Capability Host.
    assert 'environment["NOTESCTL_CAPABILITY_HOST"] = "force"' in source
    for command in (
        '["permissions", "status", "--json"]',
        '["permissions", "restart-host", "--json"]',
        '["permissions", "automation", "--json"]',
        '["permissions", "speech-recognition", "--json"]',
        '["mcp", "status", "--json"]',
    ):
        assert command in source
    assert '"doctor"' not in source
    assert "NoteStore" not in source
    assert "zsh -lc" not in source
    assert '"--cli"' in source and '"--host"' in source and '"--ai-apps"' in source


def test_installer_verifies_its_bundle_before_running_a_clean_environment():
    source = (ROOT / "notesctl-installer.swift").read_text(encoding="utf-8")
    assert 'identifier "net.macstories.notesctl.installer" and anchor apple generic' in source
    assert 'certificate leaf[subject.OU] = "4W35M4UN6R"' in source
    assert '/usr/bin/codesign --verify --deep --strict -R' in source
    assert '/usr/bin/env -i HOME=' in source
    assert 'PATH=/usr/bin:/bin:/usr/sbin:/sbin' in source
    # zsh's settings folder, which --add-to-path has to write to.
    assert '${ZDOTDIR:+"ZDOTDIR=$ZDOTDIR"}' in source
    assert '"$APP/Contents/Resources/install-from-dmg.sh" "$APP"' in source
    assert '.posixPermissions: 0o700' in source


def _helper_env(tmp_path, monkeypatch, cli_path=None):
    helper = tmp_path / "notesctl-permissions"
    helper.write_text("#!/bin/sh\n", encoding="utf-8")
    helper.chmod(0o755)
    host = tmp_path / "NotesCTL Capability Host.app"
    calls = []
    monkeypatch.setattr(permissions, "permissions_path", lambda: helper)
    monkeypatch.setattr(permissions, "capability_host_app_path", lambda: host)
    monkeypatch.setattr(permissions, "cli_path", lambda: cli_path)
    monkeypatch.setattr(
        permissions.subprocess,
        "Popen",
        lambda args, **kwargs: calls.append((args, kwargs)),
    )
    return helper, host, calls


def test_onboarding_passes_only_paths_to_the_setup_window(tmp_path, monkeypatch):
    helper, host, calls = _helper_env(tmp_path, monkeypatch)

    result = permissions._launch_helper()

    assert result["status"] == "ok"
    args, kwargs = calls[0]
    # The window runs notesctl itself: no shell commands, no doctor.
    assert args == [str(helper), "--host", str(host)]
    assert kwargs["start_new_session"] is True
    assert result["aiApps"] is False


def test_onboarding_helper_receives_the_installed_cli_path(tmp_path, monkeypatch):
    launcher = tmp_path / "notesctl"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    _, _, calls = _helper_env(tmp_path, monkeypatch, cli_path=launcher)

    assert permissions._launch_helper()["status"] == "ok"
    args = calls[0][0]
    assert args[args.index("--cli") + 1] == str(launcher)


def test_onboard_adds_the_ai_apps_step_and_full_disk_access_does_not(tmp_path, monkeypatch, capsys):
    _, _, calls = _helper_env(tmp_path, monkeypatch)
    monkeypatch.setattr("notesctl.mcp.clients.detect_clients", lambda **_: [])

    assert cli.main(["permissions", "full-disk-access", "--json"]) == 0
    assert "--ai-apps" not in calls[-1][0]
    capsys.readouterr()
    assert cli.main(["onboard"]) == 0
    assert calls[-1][0][-1] == "--ai-apps"
    # The window connects AI apps, so onboard doesn't also prompt in Terminal.
    assert "Connect your AI apps in the NotesCTL setup window." in capsys.readouterr().out


def test_cli_path_prefers_the_running_launcher_then_bin_dir_then_path(tmp_path, monkeypatch):
    launcher = tmp_path / "launcher" / "notesctl"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    installed = bin_dir / "notesctl"
    installed.write_text("#!/bin/sh\n", encoding="utf-8")
    installed.chmod(0o755)
    monkeypatch.setenv("NOTESCTL_BIN_DIR", str(bin_dir))
    monkeypatch.setattr(permissions.Path, "home", classmethod(lambda cls: tmp_path / "nohome"))

    monkeypatch.setattr(permissions.sys, "argv", [str(launcher), "onboard"])
    assert permissions.cli_path() == launcher

    # `python -m notesctl` style argv[0] is not a launcher; fall through to NOTESCTL_BIN_DIR.
    monkeypatch.setattr(permissions.sys, "argv", [str(tmp_path / "__main__.py"), "onboard"])
    assert permissions.cli_path() == installed

    monkeypatch.delenv("NOTESCTL_BIN_DIR")
    monkeypatch.setattr(permissions.shutil, "which", lambda name: None)
    assert permissions.cli_path() is None


def test_setup_apps_end_when_their_window_closes_and_report_the_outcome():
    permissions_source = (ROOT / "notesctl-permissions.swift").read_text(encoding="utf-8")
    # Closing the window must quit: the app has no other window, and its
    # two-second status poll must not keep running in the background.
    assert (
        "func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {\n"
        "        true\n"
        "    }"
    ) in permissions_source

    # -terminate: exits 0 and never returns to app.run(), so the link setup
    # app reports "Not Now" (exit 2) from applicationWillTerminate.
    link_setup_source = (ROOT / "notesctl-link-setup.swift").read_text(encoding="utf-8")
    assert (
        "func applicationWillTerminate(_ notification: Notification) { exit(exitCode) }"
        in link_setup_source
    )
