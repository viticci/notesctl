"""Client matrix, detection, and Grok Build install link encoding."""

from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, urlparse

import pytest

from notesctl.mcp import SERVER_NAME
from notesctl.mcp import clients
from notesctl.mcp import launcher as launcher_mod


def test_config_locations_cover_every_file_target():
    relatives = {location.relative for location in clients.CONFIG_LOCATIONS}
    assert len(clients.CONFIG_LOCATIONS) >= 20
    assert ".cursor/mcp.json" in relatives
    assert "Library/Application Support/Claude/claude_desktop_config.json" in relatives
    assert ".codex/config.toml" in relatives
    assert ".config/zed/settings.json" in relatives
    roots = {location.root_key for location in clients.CONFIG_LOCATIONS}
    assert {"mcpServers", "servers", "context_servers", "mcp", "mcp_servers"} <= roots


def test_grok_build_deeplink_base64_is_exact(tmp_path, monkeypatch):
    launcher = tmp_path / "notesctl"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(launcher))

    encoded = launcher_mod.grok_build_config_json(str(launcher))
    assert encoded == (
        '{"command": '
        + json.dumps(str(launcher))
        + ', "args": ["mcp","serve","--client","grok-build"]}'
    )
    url = launcher_mod.grok_build_deeplink(str(launcher))
    parsed = urlparse(url)
    assert parsed.scheme == "cursor"
    query = parse_qs(parsed.query)
    assert query["name"] == [SERVER_NAME]
    raw = base64.b64decode(query["config"][0])
    assert raw.decode("utf-8") == encoded
    assert json.loads(raw) == {
        "command": str(launcher),
        "args": ["mcp", "serve", "--client", "grok-build"],
    }


@pytest.mark.parametrize("app_name", ["Grok Build.app", "Cursor.app"])
def test_detect_primary_clients_uses_path_and_fake_apps(tmp_path, monkeypatch, app_name):
    home = tmp_path / "home"
    apps = home / "Applications"
    apps.mkdir(parents=True)
    (apps / "Claude.app").mkdir()
    (apps / app_name).mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("claude", "codex"):
        path = bindir / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}")
    monkeypatch.setattr(clients, "application_roots", lambda: (apps,))

    detected = {item["id"]: item for item in clients.detect_clients()}
    assert detected["claude-code"]["detected"] is True
    assert detected["claude-code"]["strategy"] == clients.STRATEGY_CLAUDE_CLI
    assert detected["claude-desktop"]["detected"] is True
    assert detected["codex"]["detected"] is True
    assert detected["codex"]["strategy"] == clients.STRATEGY_CODEX_CLI
    assert detected["grok-build"]["detected"] is True
    assert detected["grok-build"]["strategy"] == clients.STRATEGY_DEEPLINK


@pytest.mark.parametrize(
    ("made", "detected"),
    [
        ("bin/agy", True),
        # `agy` installs into ~/.local/bin, which is not always on PATH.
        ("home/.gemini/antigravity/", True),
        ("home/.gemini/antigravity-cli/", True),
        # Gemini CLI keeps its settings in ~/.gemini too.
        ("home/.gemini/settings.json", False),
    ],
)
def test_antigravity_is_found_by_its_command_or_its_own_folders(tmp_path, monkeypatch, made, detected):
    path = tmp_path / made
    if made.endswith("/"):
        path.mkdir(parents=True)
    else:
        path.parent.mkdir(parents=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(clients, "application_roots", lambda: ())

    row = next(item for item in clients.detect_clients() if item["id"] == "antigravity")
    assert row["detected"] is detected
    assert row["configPath"] == str(tmp_path / "home/.gemini/config/mcp_config.json")


def test_plan_entry_prints_command_when_claude_is_missing(tmp_path, monkeypatch):
    launcher = tmp_path / "notesctl"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(launcher))
    monkeypatch.setattr(clients, "application_roots", lambda: (tmp_path / "Applications",))

    entry = clients.plan_entry("claude-code")
    assert entry["strategy"] == clients.STRATEGY_PRINT_COMMAND
    assert entry["command"] == str(launcher)
    assert entry["args"] == ["mcp", "serve", "--client", "claude-code"]
    assert entry["configPath"].endswith(".claude.json")
    assert "verified" in entry
