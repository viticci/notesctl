"""JSON and TOML MCP config merges stay surgical and dry-run safe."""

from __future__ import annotations

import json
from pathlib import Path
import tomllib

import pytest

from notesctl.mcp import config_writers
from notesctl.mcp import launcher as launcher_mod


def test_json_merge_is_idempotent_and_leaves_other_servers(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "keep-me": {"command": "/usr/bin/other", "args": ["serve"]}
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    entry = {"command": "/tmp/notesctl", "args": ["mcp", "serve", "--client", "claude-desktop"]}
    first = config_writers.merge_json_server(path, root_key="mcpServers", entry=entry)
    assert first["written"] is True
    assert first["changed"] is True
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["mcpServers"]["keep-me"]["command"] == "/usr/bin/other"
    assert payload["mcpServers"]["notesctl"] == entry
    backup = Path(first["backup"])
    assert backup.exists()

    second = config_writers.merge_json_server(path, root_key="mcpServers", entry=entry)
    assert second["changed"] is False
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["keep-me"]["command"] == (
        "/usr/bin/other"
    )


def test_json_dry_run_writes_nothing(tmp_path):
    path = tmp_path / "mcp.json"
    result = config_writers.merge_json_server(
        path,
        root_key="mcpServers",
        entry={"command": "/tmp/notesctl", "args": ["mcp", "serve", "--client", "grok-build"]},
        dry_run=True,
    )
    assert result["written"] is False
    assert not path.exists()


def test_toml_merge_round_trips_and_preserves_unrelated_tables(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "model = \"gpt-5\"\n"
        "\n"
        "[mcp_servers.other]\n"
        "command = \"foo\"\n"
        "args = [\"bar\"]\n"
        "\n"
        "[projects.demo]\n"
        "trust = true\n",
        encoding="utf-8",
    )
    command = "/Users/me/.local/bin/notesctl"
    args = ["mcp", "serve", "--client", "codex"]
    result = config_writers.merge_toml_server(path, command=command, args=args)
    text = path.read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["other"]["command"] == "foo"
    assert parsed["projects"]["demo"]["trust"] is True
    assert parsed["mcp_servers"]["notesctl"]["command"] == command
    assert parsed["mcp_servers"]["notesctl"]["args"] == args
    assert text.index("[mcp_servers.other]") < text.index("[projects.demo]")
    assert "[mcp_servers.notesctl]" in text
    assert result["server"]["command"] == command

    again = config_writers.merge_toml_server(path, command=command, args=args)
    assert again["changed"] is False
    assert path.read_text(encoding="utf-8") == text


@pytest.mark.parametrize(
    "folder", ['Jean "JJ"', "back\\nslash", "\U0001f4f7", "Caf\u00e9", "tab\there", "delete\x7f"],
    ids=["quote", "backslash-n", "emoji", "accent", "tab", "delete"],
)
def test_unusual_launcher_paths_come_back_unchanged_from_toml(folder, tmp_path):
    command = f"/Users/me/{folder}/notesctl"
    args = ["mcp", "serve", "--client", folder]
    expected = {"command": command, "args": args}
    snippet = config_writers.render_notesctl_toml_table(command, args)
    assert tomllib.loads(snippet)["mcp_servers"]["notesctl"] == expected
    # A new table and an existing one take different routes.
    for before in ("", '[mcp_servers.notesctl]\ncommand = "/old"\nargs = []\n'):
        path = tmp_path / "config.toml"
        path.write_text(before, encoding="utf-8")
        config_writers.merge_toml_server(path, command=command, args=args)
        assert config_writers.read_toml_server(path, strict=True) == expected


@pytest.mark.parametrize("character", ["\u0085", "\u2028", "\u2029"])
def test_a_unicode_line_separator_in_the_launcher_path_is_not_a_line_end(character, tmp_path):
    """TOML ends lines at a newline only. Read as a line end, the rest of the path looked like a table."""

    command = f"/Users/x/a{character}[b/notesctl"
    path = tmp_path / "config.toml"
    path.write_text(
        '[mcp_servers.notesctl]\ncommand = "old"\n\n[mcp_servers.other]\ncommand = "/opt/other"\n\n'
        '[projects.demo]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    others = {"mcp_servers": {"other": {"command": "/opt/other"}}, "projects": {"demo": {"trust_level": "trusted"}}}

    for _ in range(2):  # the second write reads the path back
        config_writers.merge_toml_server(path, command=command, args=["mcp"])
        written = tomllib.loads(path.read_text(encoding="utf-8"))
        assert written["mcp_servers"].pop("notesctl") == {"command": command, "args": ["mcp"]}
        assert written == others
    config_writers.remove_toml_server(path)
    assert tomllib.loads(path.read_text(encoding="utf-8")) == others


def test_toml_dry_run_does_not_create_file(tmp_path):
    path = tmp_path / "config.toml"
    config_writers.merge_toml_server(
        path,
        command="/tmp/notesctl",
        args=["mcp", "serve", "--client", "codex"],
        dry_run=True,
    )
    assert not path.exists()


def test_server_entry_never_uses_python(tmp_path, monkeypatch):
    launcher = tmp_path / "notesctl"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    monkeypatch.setenv(launcher_mod.LAUNCHER_ENV, str(launcher))
    entry = launcher_mod.server_entry("grok-build")
    assert Path(str(entry["command"])).name == "notesctl"
    assert "python" not in str(entry["command"]).lower()


CODEX_CONFIG = '''model = "gpt-5-codex"

[mcp_servers.notesctl]
command = "/Users/me/.local/bin/notesctl"
args = ["mcp", "serve", "--client", "codex"]

[mcp_servers.notesctl.env]
NOTESCTL_MCP_DEBUG = "1"

[projects."/Users/me/Developer/app"]
trust_level = "trusted"

[[profiles.list]]
name = "one"

[ spaced . "key" ]
value = 1

[mcp_servers.github]
command = "github-mcp"
doc = """
[mcp_servers.notesctl]
not a header
"""
'''


def _without_notesctl(parsed: dict) -> dict:
    servers = {name: server for name, server in parsed.get("mcp_servers", {}).items() if name != "notesctl"}
    return {**parsed, "mcp_servers": servers}


def test_toml_writes_touch_only_the_notesctl_table_whatever_follows_it(tmp_path):
    # Codex adds [projects."<path>"] when a folder is trusted; it, [[arrays]], spaced
    # headers, and header-like lines inside strings must all survive.
    path = tmp_path / "config.toml"
    others = _without_notesctl(tomllib.loads(CODEX_CONFIG))

    path.write_text(CODEX_CONFIG, encoding="utf-8")
    config_writers.remove_toml_server(path)
    removed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "notesctl" not in removed["mcp_servers"]
    assert _without_notesctl(removed) == others

    path.write_text(CODEX_CONFIG, encoding="utf-8")
    args = ["mcp", "serve", "--client", "codex"]
    config_writers.merge_toml_server(path, command="/opt/new/notesctl", args=args, keep_other_keys=False)
    merged = tomllib.loads(path.read_text(encoding="utf-8"))
    assert merged["mcp_servers"]["notesctl"] == {"command": "/opt/new/notesctl", "args": args}
    assert _without_notesctl(merged) == others

    quoted = CODEX_CONFIG.replace("[mcp_servers.notesctl]", '[ mcp_servers . "notesctl" ]', 1)
    path.write_text(quoted, encoding="utf-8")
    config_writers.remove_toml_server(path)
    assert _without_notesctl(tomllib.loads(path.read_text(encoding="utf-8"))) == others


def test_toml_repoint_rewrites_command_and_args_and_keeps_the_rest(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CODEX_CONFIG.replace('args = ["mcp", "serve", "--client", "codex"]', 'args = [\n  "mcp",\n  "serve",\n]\nstartup_timeout_sec = 20'), encoding="utf-8")
    args = ["mcp", "serve", "--client", "codex", "--verbose"]
    config_writers.merge_toml_server(path, command="/opt/new/notesctl", args=args, keep_other_keys=True)
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["notesctl"] == {
        "command": "/opt/new/notesctl",
        "args": args,
        "startup_timeout_sec": 20,
        "env": {"NOTESCTL_MCP_DEBUG": "1"},
    }
    assert _without_notesctl(parsed) == _without_notesctl(tomllib.loads(CODEX_CONFIG))


def test_json_repoint_keeps_env_and_other_keys(tmp_path):
    path = tmp_path / "mcp.json"
    old = {"command": "/old/notesctl", "args": ["mcp", "serve", "--client", "grok-build"], "env": {"A": "1"}, "disabled": False}
    path.write_text(json.dumps({"mcpServers": {"notesctl": old}}), encoding="utf-8")
    entry = {"command": "/new/notesctl", "args": ["mcp", "serve", "--client", "grok-build"]}
    config_writers.merge_json_server(path, root_key="mcpServers", entry=entry, keep_other_keys=True)
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["notesctl"] == {**old, **entry}


def test_configs_with_a_byte_order_mark_are_read_and_merged(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"mcpServers": {"notesctl": {"command": "/old", "args": []}}}).encode())
    assert config_writers.read_json_server(path, root_key="mcpServers", strict=True) == {"command": "/old", "args": []}
    entry = {"command": "/new/notesctl", "args": ["mcp", "serve", "--client", "claude-desktop"]}
    config_writers.merge_json_server(path, root_key="mcpServers", entry=entry)
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["notesctl"] == entry
    toml = tmp_path / "config.toml"
    toml.write_bytes(b"\xef\xbb\xbf" + CODEX_CONFIG.encode())
    assert config_writers.read_toml_server(toml, strict=True)["command"] == "/Users/me/.local/bin/notesctl"
    assert config_writers.remove_toml_server(toml)["changed"] is True


def test_unreadable_configs_raise_only_when_strict(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert config_writers.read_json_server(broken, root_key="mcpServers") is None
    with pytest.raises(ValueError, match="is not valid JSON"):
        config_writers.read_json_server(broken, root_key="mcpServers", strict=True)
    with pytest.raises(ValueError, match="is not valid JSON"):
        config_writers.merge_json_server(broken, root_key="mcpServers", entry={"command": "/x", "args": []})
    toml = tmp_path / "config.toml"
    toml.write_text("[mcp_servers.notesctl\n", encoding="utf-8")
    assert config_writers.read_toml_server(toml) is None
    with pytest.raises(ValueError, match="is not valid TOML"):
        config_writers.read_toml_server(toml, strict=True)
    with pytest.raises(ValueError, match="is not valid TOML"):
        config_writers.merge_toml_server(toml, command="/x", args=[])
    assert toml.read_text(encoding="utf-8") == "[mcp_servers.notesctl\n"


def test_a_symlinked_config_is_written_through_the_link(tmp_path):
    dotfiles = tmp_path / "dotfiles" / "claude_desktop_config.json"
    dotfiles.parent.mkdir()
    dotfiles.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    link = tmp_path / "Claude" / "claude_desktop_config.json"
    link.parent.mkdir()
    link.symlink_to(dotfiles)
    entry = {"command": "/new/notesctl", "args": ["mcp", "serve", "--client", "claude-desktop"]}
    result = config_writers.merge_json_server(link, root_key="mcpServers", entry=entry)
    assert link.is_symlink() and link.resolve() == dotfiles.resolve()
    assert json.loads(dotfiles.read_text(encoding="utf-8"))["mcpServers"] == {"other": {"command": "x"}, "notesctl": entry}
    backup = Path(result["backup"])
    assert backup == link.with_name(link.name + ".bak") and json.loads(backup.read_text(encoding="utf-8")) == {"mcpServers": {"other": {"command": "x"}}}
    assert not [item.name for item in dotfiles.parent.iterdir() if item.name.startswith(".notesctl-mcp.")]


ZED_SETTINGS = """// Zed settings
{
  "theme": "One Dark",
  // "vim_mode": true,
  "file_scan_exclusions": ["**/.git", "**/*.{tmp,}"],
}
"""


def test_a_config_with_comments_is_never_rewritten(tmp_path):
    # Zed writes a header comment; rewriting as plain JSON would drop every comment for good.
    path = tmp_path / "settings.json"
    path.write_text(ZED_SETTINGS, encoding="utf-8")
    entry = {"command": "/new/notesctl", "args": ["mcp", "serve", "--client", "zed"], "source": "custom"}
    with pytest.raises(ValueError, match="comments or trailing commas") as refused:
        config_writers.merge_json_server(path, root_key="context_servers", entry=entry)
    assert '"/new/notesctl"' in str(refused.value)  # the entry to paste by hand
    assert path.read_text(encoding="utf-8") == ZED_SETTINGS
    assert [item.name for item in tmp_path.iterdir()] == ["settings.json"]

    pasted = ZED_SETTINGS.replace('  "theme"', '  "context_servers": {"notesctl": %s},\n  "theme"' % json.dumps(entry))
    path.write_text(pasted, encoding="utf-8")
    assert config_writers.merge_json_server(path, root_key="context_servers", entry=entry)["changed"] is False
    with pytest.raises(ValueError, match="comments or trailing commas"):
        config_writers.remove_json_server(path, root_key="context_servers")
    assert path.read_text(encoding="utf-8") == pasted


def test_jsonc_trailing_commas_inside_strings_are_kept():
    text = '{\n  // c\n  "glob": "**/*.{tmp,}",\n  "a": "x,]",\n  "list": [1, 2, ],\n}'
    assert json.loads(config_writers.loads_jsonc(text)) == {"glob": "**/*.{tmp,}", "a": "x,]", "list": [1, 2]}


def test_backups_are_never_overwritten(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    original = json.dumps({"mcpServers": {"notesctl": {"command": "/old", "args": [], "env": {"A": "1"}}}})
    path.write_text(original, encoding="utf-8")
    first = config_writers.merge_json_server(path, root_key="mcpServers", entry={"command": "/one", "args": []})
    second = config_writers.merge_json_server(path, root_key="mcpServers", entry={"command": "/two", "args": []})
    assert Path(first["backup"]).name == "claude_desktop_config.json.bak"
    assert Path(second["backup"]).name == "claude_desktop_config.json.bak.1"
    assert Path(first["backup"]).read_text(encoding="utf-8") == original
    config_writers.merge_json_server(path, root_key="mcpServers", entry={"command": "/two", "args": []})
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        "claude_desktop_config.json",
        "claude_desktop_config.json.bak",
        "claude_desktop_config.json.bak.1",
    ]


def test_install_keeps_the_users_extra_keys_and_refuses_a_wrong_typed_root(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"notesctl": {"command": "/old", "args": [], "env": {"A": "1"}}}}), encoding="utf-8")
    config_writers.merge_json_server(path, root_key="mcpServers", entry={"command": "/new", "args": ["mcp", "serve"]})
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["notesctl"]["env"] == {"A": "1"}

    toml = tmp_path / "config.toml"
    toml.write_text(CODEX_CONFIG, encoding="utf-8")
    config_writers.merge_toml_server(toml, command="/opt/new/notesctl", args=["mcp", "serve"])
    assert tomllib.loads(toml.read_text(encoding="utf-8"))["mcp_servers"]["notesctl"]["env"] == {"NOTESCTL_MCP_DEBUG": "1"}

    wrong = json.dumps({"mcpServers": [{"name": "gh"}]})
    path.write_text(wrong, encoding="utf-8")
    with pytest.raises(ValueError, match="is not a JSON object"):
        config_writers.merge_json_server(path, root_key="mcpServers", entry={"command": "/new", "args": []})
    assert path.read_text(encoding="utf-8") == wrong


def test_removing_the_toml_table_keeps_the_comment_above_the_next_table(tmp_path):
    path = tmp_path / "config.toml"
    comment = "# Work GitHub server: token rotates monthly\n"
    text = (
        'model = "o3"\n\n[mcp_servers.notesctl]\ncommand = "/x/notesctl"\nargs = ["mcp", "serve"]\n\n'
        + comment
        + '[mcp_servers.github]\ncommand = "gh-mcp"\n'
    )
    path.write_text(text, encoding="utf-8")
    config_writers.remove_toml_server(path)
    assert comment + "[mcp_servers.github]" in path.read_text(encoding="utf-8")
    path.write_text(text, encoding="utf-8")
    config_writers.merge_toml_server(path, command="/y/notesctl", args=["mcp", "serve"], keep_other_keys=False)
    assert comment + "[mcp_servers.github]" in path.read_text(encoding="utf-8")
