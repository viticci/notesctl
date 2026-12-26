"""`notesctl mcp install codex-plugin`: the NotesCTL plugin for ChatGPT and Codex."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from notesctl import preferences
from notesctl.cli import main as notesctl_main
from notesctl.mcp import clients
from notesctl.mcp import launcher as launcher_mod
from tests.helpers import write_exec

# A codex stand-in: records its argv and edits ~/.codex/config.toml the way
# `codex plugin` does, so detection reads a real config.
_CODEX = f"""#!{sys.executable}
import json, os, re, sys
from pathlib import Path

home = Path(os.environ["HOME"])
args = sys.argv[1:]
with (home / "codex-argv.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\\n")
config = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
config.parent.mkdir(parents=True, exist_ok=True)
text = config.read_text() if config.exists() else ""

def drop(header):
    return "".join(block for block in re.split(r"(?m)^(?=\\[)", text) if not block.startswith(header))

if args[:3] == ["plugin", "marketplace", "add"]:
    text += '\\n[marketplaces.notesctl-local]\\nsource_type = "local"\\nsource = "' + args[3] + '"\\n'
elif args[:3] == ["plugin", "marketplace", "remove"]:
    text = drop("[marketplaces.notesctl-local]")
elif args[:2] == ["plugin", "add"]:
    text += '\\n[plugins."notesctl@notesctl-local"]\\nenabled = true\\n'
elif args[:2] == ["plugin", "remove"]:
    text = drop('[plugins."notesctl@notesctl-local"]')
elif args[:2] != ["mcp", "remove"]:
    sys.exit(1)
config.write_text(text)
"""


def _env(tmp_path, monkeypatch, *, marketplace: bool = True) -> dict[str, Path]:
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    host = home / "Applications/NotesCTL Capability Host.app"
    resources = host / "Contents/Resources"
    if marketplace:
        write_exec(resources / ".agents/plugins/marketplace.json", '{"name": "notesctl-local"}\n')
    bindir = tmp_path / "pathbin"
    write_exec(bindir / "codex", _CODEX)
    launcher = write_exec(tmp_path / "bin" / "notesctl", "#!/bin/sh\nexit 0\n")
    prefs = home / "Library/Application Support/NotesCTL/preferences.json"
    prefs.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_APP", str(host))
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(launcher))
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(prefs))
    monkeypatch.setattr(clients, "application_roots", lambda: (home / "Applications",))
    return {"home": home, "resources": resources, "launcher": launcher, "prefs": prefs}


def _codex_calls(home: Path) -> list[list[str]]:
    log = home / "codex-argv.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _run(capsys, *argv: str) -> tuple[int, dict]:
    rc = notesctl_main(list(argv))
    return rc, json.loads(capsys.readouterr().out)


def test_install_registers_the_host_marketplace_and_drops_the_plain_codex_server(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch)
    # A checkout registered earlier, and a plain Codex server for this notesctl.
    (env["home"] / ".codex/config.toml").write_text(
        '[marketplaces.notesctl-local]\nsource_type = "local"\nsource = "/checkout"\n\n'
        f'[mcp_servers.notesctl]\ncommand = "{env["launcher"]}"\nargs = ["mcp", "serve", "--client", "codex"]\n',
        encoding="utf-8",
    )

    rc, payload = _run(capsys, "mcp", "install", "codex-plugin", "--yes", "--json")

    assert rc == 0
    entry = payload["clients"][0]
    assert entry["client"] == "codex-plugin"
    assert entry["ok"] is True and entry["verified"] is True
    assert entry["replacedMarketplace"] == "/checkout"
    assert entry["removedCodexServer"] is True
    assert _codex_calls(env["home"]) == [
        ["plugin", "marketplace", "remove", "notesctl-local"],
        ["plugin", "marketplace", "add", str(env["resources"])],
        ["plugin", "add", "notesctl@notesctl-local"],
        ["mcp", "remove", "notesctl"],
    ]
    assert "mcp_servers" not in (env["home"] / ".codex/config.toml").read_text()

    rc, status = _run(capsys, "mcp", "status", "--json")
    assert status["codexPlugin"]["configured"] is True
    assert status["codexPlugin"]["marketplaceSource"] == str(env["resources"])


def test_the_plugin_is_offered_only_when_the_installed_host_carries_its_marketplace(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch, marketplace=False)

    rc, status = _run(capsys, "mcp", "status", "--json")
    assert status["codexPlugin"]["available"] is False

    rc, payload = _run(capsys, "mcp", "install", "codex-plugin", "--yes", "--json")
    assert rc == 1
    assert payload["clients"][0]["ok"] is False
    assert "has no plugin marketplace" in payload["clients"][0]["error"]
    assert _codex_calls(env["home"]) == []


def test_uninstall_removes_the_plugin_and_a_full_uninstall_includes_it(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch)
    assert _run(capsys, "mcp", "install", "codex-plugin", "--yes", "--json")[0] == 0

    rc, payload = _run(capsys, "mcp", "uninstall", "codex-plugin", "--yes", "--json")

    assert rc == 0
    assert payload["clients"][0]["changed"] is True
    assert _codex_calls(env["home"])[-2:] == [
        ["plugin", "remove", "notesctl@notesctl-local"],
        ["plugin", "marketplace", "remove", "notesctl-local"],
    ]
    assert clients.detect_codex_plugin()["configured"] is False
    assert "codex-plugin" not in json.loads(env["prefs"].read_text()).get("mcp.installed-clients", [])

    # The host's marketplace would outlive an uninstalled host, so a full uninstall removes it too.
    assert _run(capsys, "mcp", "install", "codex-plugin", "--yes", "--json")[0] == 0
    rc, payload = _run(capsys, "mcp", "uninstall", "--all", "--yes", "--json")
    assert "codex-plugin" in [item["client"] for item in payload["clients"]]
    assert clients.detect_codex_plugin()["configured"] is False


def test_uninstall_leaves_a_plugin_that_belongs_to_another_notesctl(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch)
    config = env["home"] / ".codex/config.toml"
    config.write_text(
        '[marketplaces.notesctl-local]\nsource_type = "local"\nsource = "/other/Contents/Resources"\n\n'
        '[plugins."notesctl@notesctl-local"]\nenabled = true\n',
        encoding="utf-8",
    )
    before = config.read_text(encoding="utf-8")
    # This copy installed the plugin once; the other copy registered it again since.
    preferences.add_mcp_client("codex-plugin")

    for target in ("--all", "codex-plugin"):
        for extra in (["--dry-run"], ["--yes"]):
            rc, payload = _run(capsys, "mcp", "uninstall", target, *extra, "--json")
            row = next(item for item in payload["clients"] if item["client"] == "codex-plugin")
            assert (rc, row["ok"], row["changed"], row["commands"]) == (0, True, False, [])
            assert "Left in place" in row["note"] and "/other/Contents/Resources" in row["note"]
    assert _codex_calls(env["home"]) == []
    assert config.read_text(encoding="utf-8") == before


def test_uninstall_acts_on_the_codex_settings_that_codex_home_names(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch)
    ours = (
        f'[marketplaces.notesctl-local]\nsource_type = "local"\nsource = "{env["resources"]}"\n\n'
        '[plugins."notesctl@notesctl-local"]\nenabled = true\n'
    )
    # ~/.codex holds this copy's plugin; the folder codex really uses holds another copy's.
    (env["home"] / ".codex/config.toml").write_text(ours, encoding="utf-8")
    custom = tmp_path / "codex-home/config.toml"
    custom.parent.mkdir()
    theirs = ours.replace(str(env["resources"]), "/other/Contents/Resources")
    custom.write_text(theirs, encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(custom.parent))

    _, payload = _run(capsys, "mcp", "uninstall", "codex-plugin", "--yes", "--json")
    assert "Left in place" in payload["clients"][0]["note"]
    assert _codex_calls(env["home"]) == []
    assert custom.read_text(encoding="utf-8") == theirs

    server = f'[mcp_servers.notesctl]\ncommand = "{env["launcher"]}"\nargs = ["mcp", "serve", "--client", "codex"]\n'
    custom.write_text(server, encoding="utf-8")
    _, status = _run(capsys, "mcp", "status", "--json")
    row = next(item for item in status["clients"] if item["client"] == "codex")
    assert (row["configured"], row["configPath"]) == (True, str(custom))


@pytest.mark.parametrize(
    "plugin", ["", '[plugins."notesctl@notesctl-local"]\nenabled = false\n'], ids=["source-only", "turned-off"]
)
def test_a_full_uninstall_removes_its_own_plugin_when_it_is_not_in_use(tmp_path, monkeypatch, capsys, plugin):
    env = _env(tmp_path, monkeypatch)
    config = env["home"] / ".codex/config.toml"
    config.write_text(
        f'[marketplaces.notesctl-local]\nsource_type = "local"\nsource = "{env["resources"]}"\n\n{plugin}', encoding="utf-8"
    )

    _, payload = _run(capsys, "mcp", "uninstall", "--all", "--yes", "--json")

    row = next((item for item in payload["clients"] if item["client"] == "codex-plugin"), None)
    assert row and row["ok"] and row["changed"]
    assert "notesctl-local" not in config.read_text(encoding="utf-8")


def test_uninstall_knows_its_own_plugin_under_another_spelling_of_the_path(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch)
    (tmp_path / "alias").symlink_to(env["home"])
    alias = tmp_path / "alias" / env["resources"].relative_to(env["home"])
    (env["home"] / ".codex/config.toml").write_text(
        f'[marketplaces.notesctl-local]\nsource_type = "local"\nsource = "{alias}"\n\n'
        '[plugins."notesctl@notesctl-local"]\nenabled = true\n',
        encoding="utf-8",
    )

    _, payload = _run(capsys, "mcp", "uninstall", "--all", "--yes", "--json")

    row = next(item for item in payload["clients"] if item["client"] == "codex-plugin")
    assert row["ok"] is True and row["changed"] is True
    assert clients.detect_codex_plugin()["marketplaceSource"] is None


def test_uninstall_leaves_the_plugin_of_the_app_its_own_host_links_to(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch)
    host = env["resources"].parents[1]
    other = tmp_path / "other" / host.name
    other.parent.mkdir()
    host.rename(other)
    host.symlink_to(other)
    config = env["home"] / ".codex/config.toml"
    text = (
        f'[marketplaces.notesctl-local]\nsource_type = "local"\nsource = "{other / "Contents/Resources"}"\n\n'
        '[plugins."notesctl@notesctl-local"]\nenabled = true\n'
    )
    config.write_text(text, encoding="utf-8")

    for target in ("--all", "codex-plugin"):
        assert _run(capsys, "mcp", "uninstall", target, "--yes", "--json")[0] == 0
    assert _codex_calls(env["home"]) == []
    assert config.read_text(encoding="utf-8") == text


def test_uninstalling_codex_through_its_command_reports_the_change(tmp_path, monkeypatch, capsys):
    env = _env(tmp_path, monkeypatch)
    config = env["home"] / ".codex/config.toml"
    config.write_text(f'[mcp_servers.notesctl]\ncommand = "{env["launcher"]}"\n', encoding="utf-8")
    # Remove the entry the way the real `codex mcp remove` does.
    binary = tmp_path / "pathbin/codex"
    binary.write_text(_CODEX.replace('elif args[:2] != ["mcp", "remove"]:', 'elif args[:2] == ["mcp", "remove"]:\n    text = drop("[mcp_servers.notesctl]")\nelse:'))

    rc, payload = _run(capsys, "mcp", "uninstall", "codex", "--yes", "--json")

    assert _codex_calls(env["home"]) == [["mcp", "remove", "notesctl"]]
    assert "notesctl" not in config.read_text(encoding="utf-8")
    assert (rc, payload["clients"][0]["changed"]) == (0, True)
    assert _run(capsys, "mcp", "uninstall", "codex", "--yes", "--json")[1]["clients"][0]["changed"] is False


def test_repair_routes_existing_plugin_through_its_manager(tmp_path, monkeypatch):
    from notesctl.mcp import doctor

    env = _env(tmp_path, monkeypatch)
    config = env["home"] / ".codex/config.toml"
    config.write_text(
        f'[marketplaces.notesctl-local]\nsource_type = "local"\nsource = "{env["resources"]}"\n'
        '[plugins."notesctl@notesctl-local"]\nenabled = true\n'
        f'[mcp_servers.notesctl]\ncommand = "{env["launcher"]}"\nargs = ["mcp", "serve", "--client", "codex"]\n'
    )
    # Make the stand-in's add idempotent like the real CLI.
    binary = tmp_path / "pathbin/codex"
    binary.write_text(_CODEX.replace("elif args[:2] == [\"plugin\", \"add\"]:", "elif args[:2] == [\"plugin\", \"add\"]:\n    text = drop('[plugins.')"))
    result = doctor.repair_client("codex")
    assert result["repaired"]
    assert "mcp_servers.notesctl" not in config.read_text()
    assert clients.detect_codex_plugin()["configured"]
    assert _codex_calls(env["home"]) == [["plugin", "add", "notesctl@notesctl-local"], ["mcp", "remove", "notesctl"]]
