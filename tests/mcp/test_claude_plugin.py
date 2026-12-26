"""Native Claude plugin migration, upgrade, and failure recovery."""
import json
from pathlib import Path
import subprocess

import pytest

from notesctl import VERSION
from notesctl.mcp import clients, doctor, installers
from notesctl.mcp.launcher import launcher_path


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def plugin_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    binary = tmp_path / ".local/bin/notesctl"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.setenv("NOTESCTL_MCP_LAUNCHER", str(binary))
    marketplace = tmp_path / "Applications/NotesCTL Capability Host.app/Contents/Resources"
    monkeypatch.setattr(clients, "codex_plugin_marketplace", lambda: marketplace)
    write_json(marketplace / ".claude-plugin/marketplace.json", {"name": "notesctl-local"})
    monkeypatch.setattr(installers, "which", lambda _: "/fake/claude")
    write_json(tmp_path / ".claude.json", {"mcpServers": {
        "notesctl": {"command": str(launcher_path()), "args": ["mcp", "serve"]},
        "other": {"command": "/other"},
    }})
    cache = tmp_path / ".claude/plugins/cache/notesctl-local/notesctl" / VERSION
    calls = []

    def register(version=VERSION, enabled=True):
        write_json(cache / ".mcp.json", {"notesctl": {"command": "${HOME}/.local/bin/notesctl"}})
        write_json(tmp_path / ".claude/plugins/installed_plugins.json", {"version": 2, "plugins": {
            clients.CLAUDE_PLUGIN_SELECTOR: [{"scope": "user", "version": version, "installPath": str(cache)}]
        }})
        write_json(tmp_path / ".claude/settings.json", {"enabledPlugins": {clients.CLAUDE_PLUGIN_SELECTOR: enabled, "other@market": True}})
        write_json(tmp_path / ".claude/plugins/known_marketplaces.json", {"notesctl-local": {"source": {"source": "directory", "path": str(marketplace)}}})

    def runner(argv, **kwargs):
        calls.append(argv[1:])
        if argv[1:3] == ["plugin", "install"] or argv[1:3] == ["plugin", "update"]:
            register()
        elif argv[1:3] == ["mcp", "remove"]:
            path = tmp_path / ".claude.json"
            config = json.loads(path.read_text())
            config["mcpServers"].pop("notesctl", None)
            write_json(path, config)
        elif argv[1:3] == ["plugin", "uninstall"]:
            write_json(tmp_path / ".claude/plugins/installed_plugins.json", {"version": 2, "plugins": {}})
        elif argv[1:4] == ["plugin", "marketplace", "remove"]:
            write_json(tmp_path / ".claude/plugins/known_marketplaces.json", {})
        return subprocess.CompletedProcess(argv, 0, "", "")

    return tmp_path, calls, runner, register


def test_plugin_migrates_then_updates_without_a_duplicate_and_uninstalls(plugin_env):
    home, calls, runner, register = plugin_env
    result = installers.install_one("claude-code", dry_run=False, runner=runner)
    assert result["ok"] and result["verified"] and result["removedDuplicate"]
    assert calls[-1] == ["mcp", "remove", "--scope", "user", "notesctl"]
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == {"other": {"command": "/other"}}
    assert clients.claude_plugin_info()["version"] == VERSION
    calls.clear()
    result = installers.install_one("claude-code", dry_run=False, runner=runner)
    assert result["ok"] and result["verified"]
    assert calls == [
        ["plugin", "marketplace", "update", "notesctl-local"],
        ["plugin", "update", clients.CLAUDE_PLUGIN_SELECTOR, "--scope", "user"],
    ]
    assert installers.uninstall_one("claude-code", dry_run=False, runner=runner)["ok"]
    assert not clients.claude_plugin_info()["installed"]
    assert json.loads((home / ".claude/settings.json").read_text())["enabledPlugins"]["other@market"]


def test_a_custom_claude_profile_is_read_where_the_claude_command_writes(plugin_env, monkeypatch):
    home, _calls, _runner, register = plugin_env
    register()
    assert clients.claude_plugin_info()["configured"]

    # The plugin is in ~/.claude, but this shell's claude command uses another
    # profile. Reporting ~/.claude here would send every repair to the wrong one.
    profile = home / "work-profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    info = clients.claude_plugin_info()
    assert not info["installed"] and not info["marketplaceRegistered"]
    assert info["configPath"] == str(profile / "settings.json")
    assert clients.detect_claude_code()["configPath"] == str(profile / ".claude.json")


@pytest.mark.parametrize("failure", ["command", "unverified", "old-version"])
def test_plugin_failure_preserves_the_existing_connection(plugin_env, failure):
    home, calls, runner, register = plugin_env
    before = (home / ".claude.json").read_bytes()
    def fail(argv, **kwargs):
        calls.append(argv)
        if failure == "old-version":
            register(version="0.0.1")
        return subprocess.CompletedProcess(argv, 1 if failure == "command" else 0, "", "failed" if failure == "command" else "")
    result = installers.install_one("claude-code", dry_run=False, runner=fail)
    assert not result["ok"]
    assert (home / ".claude.json").read_bytes() == before
    assert all("remove" not in call for call in calls)


def test_plugin_dry_run_and_other_installation_are_preserved(plugin_env):
    home, calls, runner, register = plugin_env
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    assert installers.install_one("claude-code", dry_run=True, runner=runner)["ok"]
    assert not calls
    assert before == {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    write_json(home / ".claude.json", {"mcpServers": {"notesctl": {"command": "/another/notesctl"}}})
    assert not installers.install_one("claude-code", dry_run=False, runner=runner)["ok"]
    assert not calls


def test_doctor_fix_replaces_an_entry_that_points_at_another_installation(plugin_env, monkeypatch):
    home, calls, runner, _register = plugin_env
    real_run = installers._run
    monkeypatch.setattr(installers, "_run", lambda argv, **kwargs: real_run(argv, **{**kwargs, "runner": runner}))
    write_json(home / ".claude.json", {"mcpServers": {
        "notesctl": {"command": "/opt/old/bin/notesctl", "args": ["mcp", "serve"]},
        "other": {"command": "/other"},
    }})
    result = doctor.repair_client("claude-code")
    assert result["repaired"], result
    assert clients.claude_plugin_info()["configured"]
    # The plugin went in first; only then did claude remove the old entry.
    assert calls[-1] == ["mcp", "remove", "--scope", "user", "notesctl"]
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == {"other": {"command": "/other"}}


def test_uninstall_removes_only_this_installations_plugin_and_its_marketplace(plugin_env, monkeypatch):
    home, calls, runner, register = plugin_env
    register()
    write_json(home / ".claude.json", {"mcpServers": {"other": {"command": "/other"}}})
    ours = clients.codex_plugin_marketplace()
    # A notesctl at another prefix: the registered marketplace is not its own.
    monkeypatch.setattr(clients, "codex_plugin_marketplace", lambda: home / "other-prefix/Resources")
    assert installers.uninstall_one("claude-code", dry_run=False, runner=runner)["ok"]
    assert not calls and clients.claude_plugin_info()["installed"]
    monkeypatch.setattr(clients, "codex_plugin_marketplace", lambda: ours)
    assert installers.uninstall_one("claude-code", dry_run=False, runner=runner)["ok"]
    assert calls == [
        ["plugin", "uninstall", clients.CLAUDE_PLUGIN_SELECTOR, "--scope", "user"],
        ["plugin", "marketplace", "remove", "notesctl-local"],
    ]
    info = clients.claude_plugin_info()
    assert not info["installed"] and not info["marketplaceRegistered"]


def test_update_refreshes_only_enabled_plugins(plugin_env, monkeypatch):
    _, _, _, register = plugin_env
    refreshed = []
    monkeypatch.setattr(installers, "install_one", lambda client, **kwargs: refreshed.append(client) or {"client": client, "ok": True})
    monkeypatch.setattr(clients, "detect_codex_plugin", lambda: {"configured": True})
    register(enabled=False)
    installers.refresh_installed_plugins()
    assert refreshed == ["codex-plugin"]
    refreshed.clear()
    register(enabled=True)
    installers.refresh_installed_plugins()
    assert refreshed == ["codex-plugin", "claude-code"]


def test_native_plugin_has_matching_version_and_portable_mcp_contract():
    root = Path(__file__).parents[2]
    plugin = root / "plugins/claude-code"
    manifest = json.loads((plugin / ".claude-plugin/plugin.json").read_text())
    assert manifest["version"] == VERSION
    assert not any(name in manifest for name in ("types", "mod", "hooks"))
    assert (plugin / "skills/notes/SKILL.md").is_file()


@pytest.mark.parametrize("manifest", ["plugins/claude-code/.mcp.json", "plugins/notesctl/mcp.json"])
def test_the_plugins_find_the_command_wherever_it_is_installed(tmp_path, manifest):
    server = json.loads((Path(__file__).parents[2] / manifest).read_text())["mcpServers"]["notesctl"]
    home, on_path = tmp_path / "home", tmp_path / "elsewhere"
    env = {"HOME": str(home), "PATH": f"{on_path}:/usr/bin:/bin"}

    def start() -> subprocess.CompletedProcess[str]:
        return subprocess.run([server["command"], *server["args"]], env=env, capture_output=True, text=True)

    nothing = start()
    assert nothing.returncode == 127 and "NotesCTL is not installed" in nothing.stderr

    client = " --client claude-code" if "claude" in manifest else ""
    env["NOTESCTL_BIN_DIR"] = str(tmp_path / "chosen")
    # Each folder wins over the ones added before it.
    for folder in (on_path, home / "bin", home / ".local/bin", tmp_path / "chosen"):
        folder.mkdir(parents=True)
        command = folder / "notesctl"
        command.write_text('#!/bin/sh\necho "$0 $*"\n')
        command.chmod(0o755)
        assert start().stdout == f"{command} mcp serve{client}\n"
