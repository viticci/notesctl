"""MCP status flags a stale launcher; doctor --fix rewrites it."""

from __future__ import annotations

import json
from pathlib import Path
import tomllib

from notesctl.mcp import clients
from notesctl.mcp import doctor as doctor_mod
from notesctl.mcp import launcher as launcher_mod
from notesctl.cli import main as notesctl_main


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _handshake_stub() -> str:
    return """\
#!/usr/bin/env python3
import json
import sys
line = sys.stdin.readline()
print(json.dumps({
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "serverInfo": {"name": "notesctl", "version": "0"},
    },
}))
"""


def test_status_flags_stale_launcher_and_doctor_fix_rewrites(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    apps = home / "Applications"
    apps.mkdir(parents=True)
    (apps / "Grok Build.app").mkdir()
    (home / ".cursor").mkdir()
    old = _write_exec(tmp_path / "old" / "notesctl", "#!/bin/sh\nexit 0\n")
    new = _write_exec(tmp_path / "new" / "notesctl", _handshake_stub())
    config = home / ".cursor" / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "notesctl": {
                        "command": str(old),
                        "args": ["mcp", "serve", "--client", "grok-build"],
                    }
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    prefs = home / "Library/Application Support/NotesCTL/preferences.json"
    prefs.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(new))
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(prefs))
    monkeypatch.setattr(clients, "application_roots", lambda: (apps,))
    monkeypatch.setattr(doctor_mod, "handshake", lambda *a, **k: {"ok": True, "argv": list(a)})

    rc = notesctl_main(["mcp", "status", "--json"])
    assert rc == 1
    status = json.loads(capsys.readouterr().out)
    grok_build = next(item for item in status["clients"] if item["client"] == "grok-build")
    assert grok_build["configured"] is True
    assert grok_build["stale"] is True
    assert grok_build["command"] == str(old)

    rc = notesctl_main(["mcp", "doctor", "--fix", "--json"])
    assert rc in {0, 1}
    payload = json.loads(capsys.readouterr().out)
    grok_build_after = next(item for item in payload["clients"] if item["client"] == "grok-build")
    assert grok_build_after["stale"] is False
    rewritten = json.loads(config.read_text(encoding="utf-8"))
    assert rewritten["mcpServers"]["notesctl"]["command"] == str(new)
    assert rewritten["mcpServers"]["notesctl"]["args"] == [
        "mcp",
        "serve",
        "--client",
        "grok-build",
    ]


def test_handshake_spawns_configured_command(tmp_path):
    stub = _write_exec(tmp_path / "notesctl", _handshake_stub())
    result = doctor_mod.handshake(str(stub), [])
    assert result["ok"] is True
    assert result["argv"] == [str(stub)]


def test_claude_log_tail_when_present(tmp_path, monkeypatch):
    home = tmp_path / "home"
    log = home / "Library/Logs/Claude/mcp-server-notesctl.log"
    log.parent.mkdir(parents=True)
    log.write_text("one\ntwo\nthree\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    payload = doctor_mod.tail_claude_log(lines=2)
    assert payload is not None
    assert payload["lines"] == ["two", "three"]


def _doctor_env(tmp_path, monkeypatch) -> dict[str, Path]:
    home = tmp_path / "home"
    apps = home / "Applications"
    apps.mkdir(parents=True)
    (apps / "Grok Build.app").mkdir()
    (home / ".cursor").mkdir()
    prefs = home / "Library/Application Support/NotesCTL/preferences.json"
    prefs.parent.mkdir(parents=True)
    new = _write_exec(tmp_path / "new" / "notesctl", _handshake_stub())
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(new))
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(prefs))
    monkeypatch.setattr(clients, "application_roots", lambda: (apps,))
    monkeypatch.setattr(doctor_mod, "handshake", lambda *a, **k: {"ok": True, "argv": list(a)})
    return {
        "home": home,
        "new": new,
        "old": _write_exec(tmp_path / "old" / "notesctl", "#!/bin/sh\nexit 0\n"),
        "grok-build": home / ".cursor" / "mcp.json",
        "codex": home / ".codex" / "config.toml",
    }


def _row(payload: dict, client: str) -> dict:
    return next(item for item in payload["clients"] if item["client"] == client)


def test_added_flags_and_env_are_not_stale_and_fix_keeps_them(tmp_path, monkeypatch, capsys):
    env = _doctor_env(tmp_path, monkeypatch)
    server = {
        "command": str(env["new"]),
        "args": ["mcp", "serve", "--client", "grok-build", "--verbose"],
        "env": {"NOTESCTL_MCP_DEBUG": "1"},
        "disabled": False,
    }
    env["grok-build"].write_text(json.dumps({"mcpServers": {"notesctl": server}}), encoding="utf-8")
    assert notesctl_main(["mcp", "status", "--json"]) == 0
    assert _row(json.loads(capsys.readouterr().out), "grok-build")["stale"] is False

    # After a reinstall to another prefix only the launcher path changes.
    env["grok-build"].write_text(json.dumps({"mcpServers": {"notesctl": {**server, "command": str(env["old"])}}}), encoding="utf-8")
    assert notesctl_main(["mcp", "status", "--json"]) == 1
    assert _row(json.loads(capsys.readouterr().out), "grok-build")["stale"] is True
    notesctl_main(["mcp", "doctor", "--fix", "--json"])
    assert _row(json.loads(capsys.readouterr().out), "grok-build")["stale"] is False
    assert json.loads(env["grok-build"].read_text(encoding="utf-8"))["mcpServers"]["notesctl"] == server


def test_fix_repoints_codex_in_place(tmp_path, monkeypatch, capsys):
    env = _doctor_env(tmp_path, monkeypatch)
    env["codex"].parent.mkdir()
    env["codex"].write_text(
        "[mcp_servers.notesctl]\n"
        f'command = "{env["old"]}"\n'
        'args = ["mcp", "serve", "--client", "codex", "--isolate"]\n'
        "startup_timeout_sec = 30\n"
        "\n"
        "[mcp_servers.notesctl.env]\n"
        'NOTESCTL_MCP_DEBUG = "1"\n'
        "\n"
        '[projects."/Users/me/Developer/app"]\n'
        'trust_level = "trusted"\n',
        encoding="utf-8",
    )
    notesctl_main(["mcp", "doctor", "--fix", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert _row(payload, "codex")["stale"] is False
    parsed = tomllib.loads(env["codex"].read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["notesctl"] == {
        "command": str(env["new"]),
        "args": ["mcp", "serve", "--client", "codex", "--isolate"],
        "startup_timeout_sec": 30,
        "env": {"NOTESCTL_MCP_DEBUG": "1"},
    }
    assert parsed["projects"] == {"/Users/me/Developer/app": {"trust_level": "trusted"}}


def test_status_reports_an_unreadable_config_instead_of_not_configured(tmp_path, monkeypatch, capsys):
    env = _doctor_env(tmp_path, monkeypatch)
    env["grok-build"].write_text("{not json", encoding="utf-8")
    assert notesctl_main(["mcp", "status", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    grok_build = _row(payload, "grok-build")
    assert payload["status"] == "error"
    assert grok_build["configured"] is False and "is not valid JSON" in grok_build["error"]
    assert notesctl_main(["mcp", "status"]) == 1
    assert "Grok Build: unreadable config: " in capsys.readouterr().out
