"""MCP install / uninstall / config CLI surface."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from notesctl import preferences
from notesctl.mcp import clients, installers
from notesctl.mcp import launcher as launcher_mod
from notesctl.cli import main as notesctl_main


_CLAUDE = """#!/bin/sh
if [ "$1" = mcp ] && [ "$2" = add ]; then echo added; exit 0; fi
if [ "$1" = mcp ] && [ "$2" = get ]; then echo notesctl; exit 0; fi
if [ "$1" = mcp ] && [ "$2" = remove ]; then exit 0; fi
exit 1
"""
_CODEX = """#!/bin/sh
if [ "$1" = mcp ] && [ "$2" = add ]; then echo added; exit 0; fi
if [ "$1" = mcp ] && [ "$2" = get ]; then echo notesctl; exit 0; fi
if [ "$1" = mcp ] && [ "$2" = remove ]; then exit 0; fi
exit 1
"""


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _install_env(tmp_path, monkeypatch, *, claude: bool = True, codex: bool = True):
    home = tmp_path / "home"
    apps = home / "Applications"
    apps.mkdir(parents=True)
    (apps / "Claude.app").mkdir()
    (apps / "Grok Build.app").mkdir()
    (apps / "Codex.app").mkdir()
    (home / ".cursor").mkdir()
    bindir = tmp_path / "pathbin"
    bindir.mkdir()
    if claude:
        _write_exec(bindir / "claude", _CLAUDE)
    if codex:
        _write_exec(bindir / "codex", _CODEX)
    launcher = _write_exec(tmp_path / "bin" / "notesctl", "#!/bin/sh\nexit 0\n")
    prefs = home / "Library/Application Support/NotesCTL/preferences.json"
    prefs.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(launcher))
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(prefs))
    monkeypatch.setenv("NOTESCTL_MCP_POLL_TIMEOUT", "0")
    monkeypatch.setattr(clients, "application_roots", lambda: (apps,))
    from notesctl.mcp import installers

    monkeypatch.setattr(installers, "_open_url", lambda url: True)
    monkeypatch.setattr(installers, "_interactive", lambda: False)
    return {
        "home": home,
        "launcher": launcher,
        "apps": apps,
        "bindir": bindir,
        "prefs": prefs,
    }


def test_install_all_yes_json_reports_detected_clients(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    rc = notesctl_main(["mcp", "install", "--all", "--yes", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    by_id = {item["client"]: item for item in payload["clients"]}
    assert set(by_id) == {"claude-code", "claude-desktop", "codex", "grok-build"}
    for item in payload["clients"]:
        assert item["strategy"]
        assert item["configPath"]
        assert item["command"] == str(env["launcher"])
        assert "verified" in item
        assert "python" not in item["command"]
    assert by_id["claude-code"]["strategy"] == "claude-cli"
    assert by_id["claude-desktop"]["strategy"] == "json-merge"
    assert by_id["codex"]["strategy"] == "codex-cli"
    assert by_id["grok-build"]["strategy"] == "deeplink"
    desktop = env["home"] / "Library/Application Support/Claude/claude_desktop_config.json"
    written = json.loads(desktop.read_text(encoding="utf-8"))
    assert written["mcpServers"]["notesctl"]["command"] == str(env["launcher"])
    assert written["mcpServers"]["notesctl"]["args"] == [
        "mcp",
        "serve",
        "--client",
        "claude-desktop",
    ]


def test_all_plans_the_chatgpt_plugin_once(monkeypatch):
    from notesctl import preferences
    from notesctl.mcp import installers

    monkeypatch.setattr(installers, "detected_ids", lambda: ["codex", "grok-build"])
    monkeypatch.setattr(preferences, "mcp_installed_clients", lambda: ["codex-plugin", "tailscale"])
    monkeypatch.setattr(clients, "detect_codex_plugin", lambda: {"configured": True})
    # Connecting Codex already refreshes the plugin, so it is not listed again.
    assert installers.resolve_client_ids(None, all_clients=True) == ["codex", "grok-build", "tailscale"]

    monkeypatch.setattr(clients, "detect_codex_plugin", lambda: {"configured": False})
    assert installers.resolve_client_ids(None, all_clients=True) == [
        "codex",
        "grok-build",
        "codex-plugin",
        "tailscale",
    ]


def test_notesctl_mcp_install_all_uses_main_cli(tmp_path, monkeypatch, capsys):
    _install_env(tmp_path, monkeypatch)
    rc = notesctl_main(["mcp", "install", "--all", "--yes", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert {item["client"] for item in payload["clients"]} == {
        "claude-code",
        "claude-desktop",
        "codex",
        "grok-build",
    }


def test_missing_claude_prints_exact_command_and_skips_claude_json(
    tmp_path, monkeypatch, capsys
):
    env = _install_env(tmp_path, monkeypatch, claude=False)
    rc = notesctl_main(["mcp", "install", "claude-code", "--yes", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    entry = payload["clients"][0]
    assert entry["strategy"] == "print-command"
    expected = launcher_mod.claude_add_command(str(env["launcher"]))
    assert entry["printCommand"] == expected
    assert not (env["home"] / ".claude.json").exists()


def test_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    before = {path: path.read_bytes() for path in env["home"].rglob("*") if path.is_file()}
    rc = notesctl_main(["mcp", "install", "--all", "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dryRun"] is True
    after = {path: path.read_bytes() for path in env["home"].rglob("*") if path.is_file()}
    assert after == before
    desktop = env["home"] / "Library/Application Support/Claude/claude_desktop_config.json"
    assert not desktop.exists()


def test_grok_build_deeplink_matches_frozen_json(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    rc = notesctl_main(["mcp", "install", "grok-build", "--yes", "--json"])
    assert rc == 0
    entry = json.loads(capsys.readouterr().out)["clients"][0]
    query = parse_qs(urlparse(entry["deeplink"]).query)
    raw = base64.b64decode(query["config"][0]).decode("utf-8")
    assert raw == launcher_mod.grok_build_config_json(str(env["launcher"]))
    assert json.loads(raw) == {
        "command": str(env["launcher"]),
        "args": ["mcp", "serve", "--client", "grok-build"],
    }


def test_config_snippet_for_vscode(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    rc = notesctl_main(["mcp", "config", "--for", "vscode", "--format", "json", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rootKey"] == "servers"
    assert payload["json"]["servers"]["notesctl"]["command"] == str(env["launcher"])
    assert payload["json"]["servers"]["notesctl"]["type"] == "stdio"


def test_opencode_gets_its_local_server_shape_and_can_be_removed(tmp_path, monkeypatch, capsys):
    # OpenCode requires type "local" and one command array; a command string plus args is invalid config.
    env = _install_env(tmp_path, monkeypatch)
    expected = {"command": [str(env["launcher"]), "mcp", "serve", "--client", "opencode"], "type": "local"}
    assert notesctl_main(["mcp", "config", "--for", "opencode", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["json"]["mcp"]["notesctl"] == expected
    assert notesctl_main(["mcp", "install", "opencode", "--yes", "--json"]) == 0
    capsys.readouterr()
    config = env["home"] / ".config" / "opencode" / "opencode.json"
    assert json.loads(config.read_text(encoding="utf-8"))["mcp"]["notesctl"] == expected
    assert notesctl_main(["mcp", "uninstall", "opencode", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["clients"][0]["changed"] is True
    assert json.loads(config.read_text(encoding="utf-8"))["mcp"] == {}
    # A --path merge into OpenCode's file uses the same shape, with or without a client name.
    assert notesctl_main(["mcp", "install", "--path", str(config), "--yes", "--json"]) == 0
    capsys.readouterr()
    written = json.loads(config.read_text(encoding="utf-8"))["mcp"]["notesctl"]
    assert written == {"command": [str(env["launcher"]), "mcp", "serve", "--client", "generic"], "type": "local"}


def test_install_path_merges_custom_file(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    target = tmp_path / "custom.json"
    rc = notesctl_main(
        [
            "mcp",
            "install",
            "--path",
            str(target),
            "--root-key",
            "mcpServers",
            "--yes",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["clients"][0]["strategy"] == "json-merge"
    written = target.read_text(encoding="utf-8")
    assert json.loads(written)["mcpServers"]["notesctl"]["command"] == str(env["launcher"])
    # A file holds one app's entry, so a second name is refused instead of dropped.
    assert notesctl_main(["mcp", "install", "zed", "vscode", "--path", str(target), "--yes", "--json"]) == 2
    assert "name one app" in json.loads(capsys.readouterr().out)["message"]
    assert target.read_text(encoding="utf-8") == written


def test_uninstall_leaves_entries_that_point_at_another_notesctl(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    other = _write_exec(tmp_path / "other-prefix" / "notesctl", "#!/bin/sh\nexit 0\n")
    grok_build_config = env["home"] / ".cursor" / "mcp.json"
    grok_build_config.write_text(
        json.dumps({"mcpServers": {"notesctl": {"command": str(other), "args": ["mcp", "serve", "--client", "grok-build"]}}}),
        encoding="utf-8",
    )
    rc = notesctl_main(["mcp", "uninstall", "--all", "--yes", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    grok_build = next(item for item in payload["clients"] if item["client"] == "grok-build")
    assert grok_build["changed"] is False and "Left in place" in grok_build["note"]
    assert json.loads(grok_build_config.read_text(encoding="utf-8"))["mcpServers"]["notesctl"]["command"] == str(other)

    rc = notesctl_main(["mcp", "install", "grok-build", "--write-config", "--yes", "--json"])
    assert rc == 0
    capsys.readouterr()
    rc = notesctl_main(["mcp", "uninstall", "grok-build", "--yes", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["clients"][0]["changed"] is True
    assert "notesctl" not in json.loads(grok_build_config.read_text(encoding="utf-8"))["mcpServers"]


def _fake_tailscale(monkeypatch) -> list[str]:
    from notesctl.mcp import tailscale

    removed: list[str] = []
    monkeypatch.setattr(tailscale, "overview", lambda: {"installed": True, "configured": True, "active": True, "url": "https://mac.ts.net/notesctl"})
    monkeypatch.setattr(tailscale, "remove", lambda: removed.append("tailscale") or {"client": "tailscale", "ok": True})
    return removed


def test_uninstalling_a_named_app_leaves_remote_access_running(tmp_path, monkeypatch, capsys):
    _install_env(tmp_path, monkeypatch)
    removed = _fake_tailscale(monkeypatch)
    assert notesctl_main(["mcp", "uninstall", "claude-desktop", "--yes", "--json"]) == 0
    assert [item["client"] for item in json.loads(capsys.readouterr().out)["clients"]] == ["claude-desktop"]
    assert removed == []
    # A full uninstall still stops it.
    assert notesctl_main(["mcp", "uninstall", "--all", "--yes", "--json"]) == 0
    assert "tailscale" in [item["client"] for item in json.loads(capsys.readouterr().out)["clients"]]
    assert removed == ["tailscale"]


def test_uninstall_without_the_claude_command_is_not_a_removal(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    config = env["home"] / ".claude.json"
    entry = {"command": str(launcher_mod.launcher_path()), "args": ["mcp", "serve"]}
    config.write_text(json.dumps({"mcpServers": {"notesctl": entry}}), encoding="utf-8")
    preferences.add_mcp_client("claude-code")
    monkeypatch.setattr(installers, "which", lambda name: None)

    assert notesctl_main(["mcp", "uninstall", "claude-code", "--yes"]) == 1
    shown = capsys.readouterr().out
    assert "NotesCTL is still in Claude Code" in shown and "claude mcp remove" in shown
    assert "claude-code" in preferences.mcp_installed_clients()


def test_one_unreadable_config_fails_its_client_and_the_others_still_install(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    desktop = env["home"] / "Library/Application Support/Claude/claude_desktop_config.json"
    desktop.parent.mkdir(parents=True)
    desktop.write_text("{not json", encoding="utf-8")
    rc = notesctl_main(["mcp", "install", "claude-desktop", "codex", "--yes", "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    by_id = {item["client"]: item for item in payload["clients"]}
    assert list(by_id) == ["claude-desktop", "codex"]
    assert by_id["claude-desktop"]["ok"] is False and "is not valid JSON" in by_id["claude-desktop"]["error"]
    assert by_id["codex"]["ok"] is True
    assert desktop.read_text(encoding="utf-8") == "{not json"

    rc = notesctl_main(["mcp", "uninstall", "claude-desktop", "--yes", "--json"])
    assert rc == 1
    (entry,) = json.loads(capsys.readouterr().out)["clients"]
    assert entry["ok"] is False and "is not valid JSON" in entry["error"]
    assert entry.get("note") != "NotesCTL was not configured."


def test_the_client_flag_the_remove_alias_and_a_bare_mcp(tmp_path, monkeypatch, capsys):
    """The command forms NotesCTL shares with RemCTL, MailCTL, and PhotoCTL."""

    _install_env(tmp_path, monkeypatch)

    def run(*argv):
        assert notesctl_main(["mcp", *argv, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    installed = run("install", "claude-desktop", "--client", "grok-build", "--client", "vscode", "--write-config", "--yes")
    assert [item["client"] for item in installed["clients"]] == ["claude-desktop", "grok-build", "vscode"]

    # A dropped --client would disconnect every app.
    removed = run("remove", "--client", "vscode", "--yes")
    assert [item["client"] for item in removed["clients"]] == ["vscode"]

    status = run()
    assert status == run("status")
    assert {item["client"] for item in status["clients"] if item["configured"]} == {"claude-desktop", "grok-build"}


@pytest.mark.parametrize("name", [[""], ["--client", ""]])
@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_an_empty_app_name_is_refused_instead_of_meaning_every_app(tmp_path, monkeypatch, capsys, action, name):
    """`--client "$APP"` with APP unset must not connect or disconnect everything."""

    env = _install_env(tmp_path, monkeypatch)
    assert notesctl_main(["mcp", "install", "claude-desktop", "--yes", "--json"]) == 0
    files = [path for path in env["home"].rglob("*") if path.is_file()]
    before = {path: path.read_bytes() for path in files}
    capsys.readouterr()
    assert notesctl_main(["mcp", action, *name, "--yes", "--json"]) == 2
    assert "unknown MCP client" in json.loads(capsys.readouterr().out)["message"]
    assert {path: path.read_bytes() for path in env["home"].rglob("*") if path.is_file()} == before


def test_a_config_with_a_byte_order_mark_is_uninstalled(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    desktop = env["home"] / "Library/Application Support/Claude/claude_desktop_config.json"
    desktop.parent.mkdir(parents=True)
    server = {"command": str(env["launcher"]), "args": ["mcp", "serve", "--client", "claude-desktop"]}
    desktop.write_bytes(b"\xef\xbb\xbf" + json.dumps({"mcpServers": {"notesctl": server, "other": {"command": "x"}}}).encode())
    assert notesctl_main(["mcp", "uninstall", "claude-desktop", "--yes", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)["clients"]
    assert entry["ok"] is True and entry["changed"] is True
    assert json.loads(desktop.read_text(encoding="utf-8"))["mcpServers"] == {"other": {"command": "x"}}


def test_mcp_errors_outside_a_client_are_json_not_a_traceback(tmp_path, monkeypatch, capsys):
    _install_env(tmp_path, monkeypatch)
    python = _write_exec(tmp_path / "bin" / "python3", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(python))
    assert notesctl_main(["mcp", "install", "claude-desktop", "--yes", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error" and "must use the notesctl launcher" in payload["message"]


def test_the_name_cursor_still_works_after_the_rename(tmp_path, monkeypatch, capsys):
    from notesctl import preferences

    env = _install_env(tmp_path, monkeypatch)
    config = env["home"] / ".cursor" / "mcp.json"
    old_args = ["mcp", "serve", "--client", "cursor"]
    config.write_text(json.dumps({"mcpServers": {"notesctl": {"command": str(env["launcher"]), "args": old_args}}}), encoding="utf-8")
    preferences.set_value(preferences.MCP_INSTALLED_CLIENTS, ["cursor"])

    # The entry an older NotesCTL wrote is connected, not stale.
    notesctl_main(["mcp", "status", "--json"])
    row = next(item for item in json.loads(capsys.readouterr().out)["clients"] if item["client"] == "grok-build")
    assert (row["configured"], row["stale"]) == (True, False)
    assert preferences.mcp_installed_clients() == ["grok-build"]

    assert notesctl_main(["mcp", "uninstall", "cursor", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["clients"][0]["client"] == "grok-build"
    assert json.loads(config.read_text(encoding="utf-8"))["mcpServers"] == {}
    assert preferences.mcp_installed_clients() == []


def test_antigravity_keeps_its_own_settings_and_says_when_notesctl_is_off(tmp_path, monkeypatch, capsys):
    """Antigravity saves its switches inside the server's entry. Dropping them would turn tools back on."""

    env = _install_env(tmp_path, monkeypatch)
    config = env["home"] / ".gemini/config/mcp_config.json"
    server = {"command": str(env["launcher"]), "args": ["mcp", "serve", "--client", "antigravity"]}
    other = {"command": "/bin/other"}

    def run(*argv):
        assert notesctl_main(["mcp", *argv]) == 0
        return capsys.readouterr().out

    def entry():
        return json.loads(config.read_text(encoding="utf-8"))["mcpServers"]

    # Antigravity leaves an empty file there until a server is added.
    config.parent.mkdir(parents=True)
    config.touch()
    assert "Antigravity: not installed" in run("status")
    assert "start a new `agy` session" in run("install", "antigravity", "--yes")
    assert entry() == {"notesctl": server}

    settings = {
        "disabled": True, "enabledTools": ["notesctl_search"], "disabledTools": ["notesctl_trash"],
        "tools": {"notesctl_search": {"eager": True}}, "timeoutSeconds": 600,
    }
    remote = {"serverUrl": "https://mac.example.ts.net/notesctl", "headers": {"Authorization": "Bearer x"}}
    config.write_text(json.dumps({"mcpServers": {"other": other, "notesctl": {**remote, **settings}}}), encoding="utf-8")
    assert "agy mcp enable notesctl" in run("install", "antigravity", "--yes")
    assert entry() == {"other": other, "notesctl": {**server, **settings}}
    (again,) = json.loads(run("install", "antigravity", "--yes", "--json"))["clients"]
    assert (again["changed"], again["disabled"]) == (False, True)

    shown = run("status")
    assert "Antigravity: connected, but turned off" in shown and "agy mcp enable notesctl" in shown
    row = next(item for item in json.loads(run("status", "--json"))["clients"] if item["client"] == "antigravity")
    assert (row["configured"], row["stale"], row["disabled"]) == (True, False, True)

    run("uninstall", "antigravity", "--yes")
    assert entry() == {"other": other}


def test_gemini_cli_is_not_the_gemini_app(tmp_path, monkeypatch, capsys):
    env = _install_env(tmp_path, monkeypatch)
    assert notesctl_main(["mcp", "install", "gemini", "--yes"]) == 0
    assert "This is Gemini CLI. The Gemini app for Mac is separate" in capsys.readouterr().out
    assert (env["home"] / ".gemini/settings.json").is_file()
    assert not (env["home"] / ".gemini/config").exists()
