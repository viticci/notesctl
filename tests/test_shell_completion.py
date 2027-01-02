"""What Tab offers, and that a name from a note can't run as shell code."""

import os
import subprocess

import pytest

from notesctl import cli, shell_completion


def offered(capsys, shell, *words):
    assert cli.main(["__complete", shell, *words]) == 0
    return capsys.readouterr().out.splitlines()


def values(capsys, *words):
    return [line.split("\t")[0] for line in offered(capsys, "zsh", *words)]


def test_every_command_and_flag_comes_from_the_parser(capsys):
    commands = values(capsys, "")
    assert commands and set(commands) == {name for group in cli.COMMAND_GROUPS.values() for name in group}
    assert values(capsys, "paragraph-link", "")[:2] == ["create", "setup"]
    assert values(capsys, "help", "paragraph-link", "")[:2] == ["create", "setup"]
    flags = values(capsys, "recent", "--limit", "5", "-")
    assert {"--folder", "--json", "--help"} <= set(flags)
    assert "--limit" not in flags, "a flag that is already there is not offered again"
    assert values(capsys, "highlight", "UUID", "")[0] == "Purple"
    assert values(capsys, "recent", "--format", "") == ["plain", "table", "json"]
    assert values(capsys, "recent", "--format=") == ["--format=plain", "--format=table", "--format=json"]
    assert "tailscale" in values(capsys, "mcp", "install", "")
    assert "tailnet.editor-port" in values(capsys, "config", "set", "")
    assert values(capsys, "config", "set", "mcp.widget", "") == ["full", "compact", "off"]
    assert values(capsys, "config", "set", "tailnet.editor-port", "") in ([], [""])
    assert offered(capsys, "zsh", "import-markdown", "--file", "") == ["\tfiles"]
    for free_text in (["create", "--title", ""], ["nope", ""], ["accounts", "x", ""]):
        assert values(capsys, *free_text) in ([], [""])


def test_folders_and_notes_use_the_id_each_command_takes(basic_store, capsys):
    assert "Projects" in values(capsys, "recent", "--folder", "")
    folder_ids = values(capsys, "batch", "move", "--folder", "")
    assert folder_ids and "Projects" not in folder_ids
    assert offered(capsys, "zsh", "show", "")[1] == "7\tWelcome"
    assert "note-Welcome" in values(capsys, "--private", "pin", "")
    assert "note-Welcome" in values(capsys, "--private", "move", "")
    assert values(capsys, "move", "") in ([], [""]), "public writes take an Automation ID, which no list has"


def test_a_failed_read_is_silent(monkeypatch, capsys):
    monkeypatch.setenv("NOTESCTL_STORE_PATH", "/nonexistent/NoteStore.sqlite")
    assert cli.main(["__complete", "zsh", "recent", "--folder", ""]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == captured.err == ""


@pytest.mark.parametrize("opened", ["", '"', "'"])
def test_bash_gets_a_folder_name_it_reads_back_as_text(opened, tmp_path):
    names = ["Wo $(touch PWNED) `touch PWNED`", "Wo it's \"q\" \\n;&|*", "Wo: a=b", "Wo 日本 🎄"]
    rows = [{"kind": "folder", "name": name} for name in [*names, "Wo\nforged", "Other"]]
    found = shell_completion.answer(
        "bash", ["recent", "--folder", f"{opened}Wo"], cli.shared_parser(), lambda _argv: rows
    ).splitlines()
    typed = "\n".join(f"printf '%s\\n' {opened}{value}{opened}" for value in found)
    result = subprocess.run(["/bin/bash", "-c", typed], capture_output=True, text=True, cwd=tmp_path, check=True)
    assert result.stdout.splitlines() == names
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("words", [["--format=js"], ["--format", "=", "js"], ["--format", "js"]])
def test_bash_completes_after_an_equals_sign(words):
    assert shell_completion.answer("bash", ["recent", *words], cli.shared_parser(), lambda _argv: []) == "json"


def test_scripts_name_only_our_own_short_names(tmp_path, monkeypatch, capsys):
    (tmp_path / "notesctl").write_text("")
    (tmp_path / "nctl").symlink_to("notesctl")
    (tmp_path / "notes").write_text("another program")
    monkeypatch.setenv("NOTESCTL_BIN_DIR", str(tmp_path))
    for shell, last_line in (("zsh", "  compdef _notesctl notesctl nctl"), ("bash", "complete -o default -F _notesctl notesctl nctl")):
        assert cli.main(["completion", shell]) == 0
        script = capsys.readouterr().out
        assert last_line in script.splitlines()
        subprocess.run([f"/bin/{shell}", "-n"], input=script, text=True, check=True)
    assert cli.main(["completion", "fish"]) == 0
    assert "for name in notesctl nctl\n" in capsys.readouterr().out
