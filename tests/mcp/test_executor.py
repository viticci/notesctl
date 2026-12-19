"""Executor: envelopes, notesctl_run policy, crash containment, and the subprocess mode."""

from __future__ import annotations

import json

import pytest

import notesctl.cli
from notesctl import preferences
from notesctl.mcp.catalog import TOOLS_BY_NAME
from notesctl.mcp.executor import Executor, _is_set, _parse_run_argv, _validate_run_argv
from notesctl.mcp.jsonrpc import INVALID_PARAMS, JsonRpcError

SEARCH = TOOLS_BY_NAME["notesctl_search"]
RUN = TOOLS_BY_NAME["notesctl_run"]


@pytest.fixture
def executor():
    worker = Executor()
    try:
        yield worker
    finally:
        worker.close()


def test_search_returns_parsed_result_once(executor: Executor) -> None:
    payload = executor.call_tool(SEARCH, {"query": "Welcome", "limit": 5})
    assert payload["tool"] == "notesctl_search"
    assert payload["exitCode"] == 0 and payload["succeeded"] is True
    assert payload["result"] and payload["stdout"] == ""  # the JSON is not repeated as text
    assert payload["truncated"] is False
    assert isinstance(payload["durationSeconds"], float)


def test_run_policy_is_enforced_before_the_cli() -> None:
    for argv in (["delete", "1"], ["rmfolder", "Notes"], ["attach", "1"], ["config", "list"], ["permissions"], ["onboard"], ["edit", "1"], ["smart-folder", "list"], ["mcp", "status"]):
        with pytest.raises(JsonRpcError, match="refuses") as caught:
            _validate_run_argv(argv)
        assert caught.value.code == INVALID_PARAMS
    with pytest.raises(JsonRpcError, match="refuses batch without --dry-run"):
        _validate_run_argv(["batch", "--apply"])
    with pytest.raises(JsonRpcError, match="mcp.run-writes"):
        _validate_run_argv(["mkfolder", "X"])
    with pytest.raises(JsonRpcError, match="mcp.run-writes"):
        _validate_run_argv(["open", "1", "--launch"])
    with pytest.raises(JsonRpcError, match="at least one command"):
        _validate_run_argv(["--private"])
    with pytest.raises(JsonRpcError, match="at least one command"):
        _validate_run_argv([])
    _validate_run_argv(["folders"])
    # Global flags that print and exit are read-only, with or without a command.
    for argv in (["--help"], ["-h"], ["--version"], ["show", "--help"]):
        _validate_run_argv(argv)
    preferences.set_value(preferences.MCP_RUN_WRITES, True)
    try:
        _validate_run_argv(["mkfolder", "X"])
        with pytest.raises(JsonRpcError, match="refuses"):
            _validate_run_argv(["delete", "1"])
    finally:
        preferences.unset(preferences.MCP_RUN_WRITES)


def test_run_cannot_turn_on_run_writes_through_a_format_value(executor: Executor) -> None:
    with pytest.raises(JsonRpcError, match="refuses `notesctl config`"):
        executor.call_tool(RUN, {"args": ["--format", "table", "config", "set", "mcp.run-writes", "true"]})
    assert not preferences.get(preferences.MCP_RUN_WRITES)


def test_run_executes_read_only_commands(executor: Executor) -> None:
    payload = executor.call_tool(RUN, {"args": ["folders"]})
    assert payload["succeeded"] is True and isinstance(payload["result"], list)


def test_cli_crash_becomes_a_tool_error(executor: Executor, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(argv):
        raise RuntimeError("boom")

    monkeypatch.setattr(notesctl.cli, "main", explode)
    payload = executor.call_tool(SEARCH, {"query": "x"})
    assert payload["succeeded"] is False and payload["exitCode"] == 1
    assert "RuntimeError: boom" in payload["stderr"]


def test_non_json_output_stays_as_text(executor: Executor, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notesctl.cli, "main", lambda argv: print("plain text") or 0)
    payload = executor.run(["stats"], tool="notesctl_run")
    assert payload["result"] == {} and payload["stdout"] == "plain text\n"


def test_locked_listing_never_gives_an_ai_app_the_password_hint(executor: Executor, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"id": 7, "title": "Bank", "passwordHint": "dog's name + year"}]
    monkeypatch.setattr(notesctl.cli, "main", lambda argv: print(json.dumps(rows)) or 0)
    payload = executor.run(["locked"], tool="notesctl_run")
    assert payload["result"] == [{"id": 7, "title": "Bank"}]
    assert "dog's name" not in json.dumps(payload)


def test_a_json_null_result_stays_null(executor: Executor, monkeypatch: pytest.MonkeyPatch) -> None:
    # attachments --first-image prints null for a note with no image.
    monkeypatch.setattr(notesctl.cli, "main", lambda argv: print("null") or 0)
    payload = executor.call_tool(TOOLS_BY_NAME["notesctl_attachments"], {"note_id": "N", "first_image": True})
    assert payload["result"] is None and payload["stdout"] == ""


def test_oversized_json_is_returned_as_clipped_text(executor: Executor, monkeypatch: pytest.MonkeyPatch) -> None:
    big = json.dumps({"markdown": "x" * 60_000})
    monkeypatch.setattr(notesctl.cli, "main", lambda argv: print(big) or 0)
    payload = executor.run(["show", "1"], tool="notesctl_show")
    assert payload["result"] == {} and payload["truncated"] is True
    assert len(payload["stdout"].encode("utf-8")) <= 48_000


def test_show_is_shaped_before_the_size_limit_so_paths_never_leak(executor, monkeypatch) -> None:
    media = "/Users/x/Library/Group Containers/group.com.apple.notes/Accounts/A/Media"
    attachments = [{"identifier": f"ATT-{index}", "paths": [f"{media}/{index}/scan.jpg"]} for index in range(500)]
    note = {"identifier": "N", "folderIdentifier": "F", "attachments": attachments, "markdown": "x" * 10_000}
    monkeypatch.setattr(notesctl.cli, "main", lambda argv: print(json.dumps(note)) or 0)
    # Too large only because of its paths: once they are stripped, the note fits.
    payload = executor.call_tool(TOOLS_BY_NAME["notesctl_show"], {"note_id": "N"})
    assert payload["truncated"] is False and payload["result"]["attachments"][0] == {"identifier": "ATT-0"}
    # Too large even without them: the clipped text is the shaped note, not the raw output.
    note["markdown"] = "x" * 60_000
    payload = executor.call_tool(TOOLS_BY_NAME["notesctl_show"], {"note_id": "N"})
    assert payload["truncated"] is True and payload["result"] == {}
    assert payload["stdout"].startswith('{"identifier":"N"') and media not in payload["stdout"]


def test_result_limit_counts_utf8_bytes(executor, monkeypatch):
    monkeypatch.setattr(notesctl.cli, "main", lambda argv: print(json.dumps({"text": "😀" * 20_000}, ensure_ascii=False)) or 0)
    payload = executor.run(["stats"])
    assert payload["truncated"] is True
    assert payload["result"] == {}
    assert len(payload["stdout"].encode("utf-8")) <= 48_000


def test_isolated_subprocess_matches_inprocess_search(executor: Executor) -> None:
    isolated = Executor(isolate=True)
    try:
        expected = executor.call_tool(SEARCH, {"query": "Welcome", "limit": 5})
        actual = isolated.call_tool(SEARCH, {"query": "Welcome", "limit": 5})
    finally:
        isolated.close()
    assert actual["succeeded"] is True
    assert actual["result"] == expected["result"]


def test_isolated_subprocess_uses_its_own_package_outside_the_checkout(executor, tmp_path, monkeypatch):
    expected = executor.call_tool(SEARCH, {"query": "Welcome", "limit": 5})
    # A GUI client can launch the installed server from any working directory.
    # Neither that directory nor PYTHONPATH may select a different package.
    (tmp_path / "notesctl.py").write_text("raise RuntimeError('wrong notesctl')\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    isolated = Executor(isolate=True)
    try:
        actual = isolated.call_tool(SEARCH, {"query": "Welcome", "limit": 5})
    finally:
        isolated.close()
    assert actual["succeeded"] is True, actual
    assert actual["result"] == expected["result"]


def _policy(monkeypatch: pytest.MonkeyPatch, *, writes: bool, rich_links: bool = False, roots: list[str] | None = None) -> None:
    """Stub the preferences notesctl_run reads."""

    values = {
        preferences.MCP_RUN_WRITES: writes,
        preferences.MCP_RICH_LINKS: rich_links,
        preferences.MCP_ATTACH_ROOTS: roots or [],
    }
    monkeypatch.setattr("notesctl.mcp.executor.preferences.get", lambda key, default=None: values.get(key, default))


def test_run_refuses_export_to_files_until_writes_are_allowed(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _policy(monkeypatch, writes=False, roots=[str(tmp_path)])
    _validate_run_argv(["export", "--note", "1", "--export-format", "markdown"])
    for argv in (
        ["export", "--note", "1", "--export-format", "markdown", "--output", f"{tmp_path}/x.md"],
        ["export", "--note", "1", "--export-format", "markdown", f"--output={tmp_path}/x.md"],
        ["export", "--note", "1", "--assets-dir", f"{tmp_path}/assets"],
    ):
        with pytest.raises(JsonRpcError, match="mcp.run-writes"):
            _validate_run_argv(argv)
    _policy(monkeypatch, writes=True, roots=[str(tmp_path)])
    _validate_run_argv(["export", "--note", "1", "--export-format", "markdown", "--output", f"{tmp_path}/x.md"])


def test_run_policy_reads_the_command_the_cli_will_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # --format takes a value; the command after it is still the one checked.
    monkeypatch.setattr("notesctl.mcp.executor.preferences.get", lambda key, default=None: False)
    for argv in (
        ["--format", "table", "config", "set", "mcp.run-writes", "true"],
        ["--format", "table", "delete", "x"],
        ["--format", "table", "--private", "delete", "x", "--unguarded"],
        ["--format", "table", "mcp", "install", "tailscale", "--yes"],
        ["--format=table", "config", "list"],
    ):
        with pytest.raises(JsonRpcError, match="refuses `notesctl"):
            _validate_run_argv(argv)
    _validate_run_argv(["--format", "table", "stats"])
    monkeypatch.setattr("notesctl.mcp.executor.preferences.get", lambda key, default=None: True)
    for argv in (["--format", "json", "mcp", "status"], ["--format", "plain", "config", "list"]):
        with pytest.raises(JsonRpcError, match="refuses `notesctl"):
            _validate_run_argv(argv)


def test_run_gates_every_write_mode_of_allowlisted_commands(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _policy(monkeypatch, writes=False, roots=[str(tmp_path)])
    uuid = "1C2D3E4F-0000-4000-8000-000000000001"
    writes = (
        ["attachments", "--note-id", "1", "--export-dir", f"{tmp_path}/out"],
        ["paper", "1", "--png", f"{tmp_path}/drawing.png"],
        ["--private", "paper", uuid, "--from-svg", f"{tmp_path}/any.svg"],
        ["--private", "paper", uuid, "--drawing-json", f"{tmp_path}/d.json"],
        ["export", "--note", "1", "--export-format", "html", "--output", f"{tmp_path}/x.html"],
        ["open", "1", "--launch"],
        ["reveal", "1"],
    )
    # An empty value is still the option: the CLI reads "" as its working directory.
    empty_values = (
        ["attachments", "--note-id", "1", "--export-dir="],
        ["paper", "1", "--png="],
        ["export", "--note", "1", "--template-file", "-", "--output="],
        ["export", "--note", "1", "--template-file", "-", "--assets-dir="],
    )
    for argv in writes:
        with pytest.raises(JsonRpcError, match="mcp.run-writes") as caught:
            _validate_run_argv(argv)
        assert caught.value.code == INVALID_PARAMS
    # The CLI's parser refuses an empty path outright, so notesctl prints usage and runs nothing.
    for argv in empty_values:
        assert _parse_run_argv(argv) is None
    assert _is_set("") and not _is_set(None) and not _is_set(False)  # the gate itself counts "" as given
    for argv in (["attachments", "--note-id", "1"], ["paper", "1", "--svg"], ["open", "1"]):
        _validate_run_argv(argv)
    _policy(monkeypatch, writes=True, roots=[str(tmp_path)])
    for argv in writes:
        _validate_run_argv(argv)



def test_run_confines_file_options_to_the_attach_roots(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    (tmp_path / "outside").mkdir()
    (root / "escape").symlink_to(tmp_path / "outside")
    _policy(monkeypatch, writes=True, roots=[str(root)])
    for value in (
        str(tmp_path / "outside" / "x.md"),
        f"{root}/../outside/x.md",
        str(root / "escape" / "x.md"),
        str(root / ".hidden" / "x.md"),
        "x.md",
        "~/Documents/x.md",
    ):
        with pytest.raises(JsonRpcError, match="mcp.attach-roots|hidden") as caught:
            _validate_run_argv(["export", "--note", "1", "--output", value])
        assert caught.value.code == INVALID_PARAMS
    _validate_run_argv(["export", "--note", "1", "--output", str(root / "Exports" / "x.md")])
    # argparse keeps the last value but the output planner authorizes the first, so both must be one value.
    with pytest.raises(JsonRpcError, match="at most once"):
        _validate_run_argv(
            ["export", "--note", "1", "--output", str(tmp_path / "outside" / "x.md"), "--output", str(root / "x.md")]
        )


def test_run_read_options_do_not_reveal_files_outside_the_attach_roots(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _policy(monkeypatch, writes=False, roots=[str(tmp_path)])
    for argv in (
        ["paper", "--analyze-svg", "/etc/hosts"],
        ["paper", "--analyze-svg", "/no/such/file.svg"],
        ["export", "--note", "1", "--template-file", "/etc/hosts"],
    ):
        with pytest.raises(JsonRpcError, match="outside the folders"):
            _validate_run_argv(argv)
    _validate_run_argv(["export", "--note", "1", "--template-file", "-"])
    _validate_run_argv(["paper", "--analyze-svg", str(tmp_path / "drawing.svg")])


def test_run_allows_only_stored_transcripts_without_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    # Live recognition can hold the single MCP worker for minutes.
    _policy(monkeypatch, writes=False)
    with pytest.raises(JsonRpcError, match="--stored"):
        _validate_run_argv(["transcribe", "1"])
    _validate_run_argv(["transcribe", "1", "--stored"])


def test_run_writes_change_notes_but_never_read_files_or_skip_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    _policy(monkeypatch, writes=True)
    attachment = json.dumps([{"type": "attachment", "file": "/etc/hosts"}])
    refused = (
        (["template", "editor", "--no-open"], "", "refuses `notesctl template`"),
        (["template", "save", "x", "--file", "/etc/hosts"], "", "refuses `notesctl template`"),
        (["paragraph-link", "setup", "--enable"], "", "refuses `notesctl paragraph-link`"),
        (["workspace", "--request", "{}"], "", "refuses `notesctl workspace`"),
        (["append", "--id", "x", "--text", "y", "--unguarded"], "", "--unguarded"),
        (["checklist", "x", "a", "--replace"], "", "--replace"),
        (["compose", "--title", "x", "--blocks", attachment], "", "attachment"),
        (["compose", "--title", "x", "--file", "/tmp/blocks.json"], "", "--file"),
        (["compose", "--title", "x", "--file", "-"], attachment, "attachment"),
        (["compose", "--title", "x"], json.dumps({"blocks": [{"type": "body", "filePath": "/etc/hosts"}]}), "attachment"),
        (["--private", "import-markdown", "--file", "/etc/hosts", "--title", "x"], "", "--file"),
    )
    for argv, stdin, message in refused:
        with pytest.raises(JsonRpcError, match=message) as caught:
            _validate_run_argv(argv, stdin)
        assert caught.value.code == INVALID_PARAMS
    body = json.dumps([{"type": "body", "text": "hello"}])
    _validate_run_argv(["compose", "--title", "x", "--blocks", body])
    _validate_run_argv(["compose", "--title", "x", "--file", "-"], body)
    _validate_run_argv(["append", "--id", "x", "--text", "y", "--if-revision", "r"])


def test_run_refuses_rich_links_until_the_preference_allows_them(monkeypatch: pytest.MonkeyPatch) -> None:
    _policy(monkeypatch, writes=True)
    no_mode = json.dumps([{"type": "link", "url": "https://example.com"}])
    rich = json.dumps([{"type": "link", "url": "https://example.com", "linkMode": "rich"}])
    plain = json.dumps([{"type": "link", "url": "https://example.com", "linkMode": "hyperlink", "text": "x"}])
    for argv, stdin in (
        (["compose", "--title", "x", "--blocks", no_mode], ""),
        (["compose", "--title", "x"], rich),
        (["--private", "link", "https://example.com", "--title", "x"], ""),
    ):
        with pytest.raises(JsonRpcError, match="mcp.rich-links"):
            _validate_run_argv(argv, stdin)
    _validate_run_argv(["compose", "--title", "x", "--blocks", plain])
    _validate_run_argv(["--private", "link", "https://example.com", "--id", "x", "--mode", "raw"])
    _policy(monkeypatch, writes=True, rich_links=True)
    _validate_run_argv(["compose", "--title", "x", "--blocks", rich])


def test_run_refuses_batch_apply_even_with_writes_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("notesctl.mcp.executor.preferences.get", lambda key, default=None: True)
    items = json.dumps([{"id": "1C2D3E4F-0000-4000-8000-000000000001", "revision": "r"}])
    with pytest.raises(JsonRpcError, match="refuses batch without --dry-run"):
        _validate_run_argv(["--private", "batch", "delete", "--items", items])
    _validate_run_argv(["--private", "batch", "delete", "--items", items, "--dry-run"])


def test_run_exports_straight_into_an_allowed_folder(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Exporting into ~/Downloads itself is the ordinary case; a file option still needs a name below it.
    allowed = tmp_path / "Downloads"
    allowed.mkdir()
    _policy(monkeypatch, writes=True, roots=[str(allowed)])
    _validate_run_argv(["attachments", "--note-id", "1", "--export-dir", str(allowed)])
    _validate_run_argv(["export", "--note", "1", "--output", f"{allowed}/n.html", "--assets-dir", str(allowed)])
    with pytest.raises(JsonRpcError, match="outside the folders"):
        _validate_run_argv(["export", "--note", "1", "--output", str(allowed)])
