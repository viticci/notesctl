"""Onboard's final Connect your AI apps step."""

from __future__ import annotations

import json
from pathlib import Path

from notesctl import cli
from notesctl import permissions
from notesctl.mcp import clients
from notesctl.mcp import launcher as launcher_mod
from notesctl.mcp.installers import attach_onboard_mcp_step


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    apps = home / "Applications"
    apps.mkdir(parents=True)
    (apps / "Claude.app").mkdir()
    (apps / "Grok Build.app").mkdir()
    (home / ".cursor").mkdir()
    bindir = tmp_path / "pathbin"
    bindir.mkdir()
    for name, script in (
        (
            "claude",
            "#!/bin/sh\nif [ \"$2\" = add ] || [ \"$2\" = get ] || [ \"$2\" = remove ]; then exit 0; fi\nexit 1\n",
        ),
        (
            "codex",
            "#!/bin/sh\nif [ \"$2\" = add ] || [ \"$2\" = get ] || [ \"$2\" = remove ]; then exit 0; fi\nexit 1\n",
        ),
    ):
        _write_exec(bindir / name, script)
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
    return home


def test_onboard_json_prints_plan_and_keeps_permission_targets(
    tmp_path, monkeypatch, capsys
):
    _env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        permissions,
        "open_full_disk_access",
        lambda **_: {"status": "ok", "opened": "notesctl-permissions", "targets": ["handler"]},
    )
    rc = cli.main(["onboard", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["targets"] == ["handler"]
    assert payload["mcp"]["title"] == "Connect your AI apps"
    assert payload["mcp"]["status"] == "plan"
    guidance = payload["mcp"]["guidance"]
    assert "Prefer dedicated notesctl_*" in guidance
    assert "notesctl ... --json" in guidance
    assert "revisionBefore" in guidance
    assert "mcp.run-writes defaults off" in guidance
    assert "hand-edit" in guidance
    ids = {item["client"] for item in payload["mcp"]["clients"]}
    assert ids == {"claude-code", "claude-desktop", "codex", "grok-build"}
    desktop = tmp_path / "home/Library/Application Support/Claude/claude_desktop_config.json"
    assert not desktop.exists()


def test_onboard_yes_json_installs_detected_clients(tmp_path, monkeypatch, capsys):
    home = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        permissions,
        "open_full_disk_access",
        lambda **_: {"status": "ok", "opened": "notesctl-permissions", "targets": ["handler"]},
    )
    rc = cli.main(["onboard", "--yes", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["targets"] == ["handler"]
    assert payload["mcp"]["status"] == "ok"
    ids = {item["client"] for item in payload["mcp"]["clients"]}
    assert ids == {"claude-code", "claude-desktop", "codex", "grok-build"}
    desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"
    assert desktop.is_file()


def test_attach_onboard_mcp_step_none_when_no_apps(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setenv(
        launcher_mod.LAUNCHER_ENV, str(_write_exec(tmp_path / "notesctl", "#!/bin/sh\n"))
    )
    monkeypatch.setattr(clients, "application_roots", lambda: (tmp_path / "Applications",))
    data = attach_onboard_mcp_step({"status": "ok", "targets": ["handler"]}, yes=True, json_mode=True)
    assert data["targets"] == ["handler"]
    assert data["mcp"]["status"] == "none"
