import json

import argparse
import errno
import gzip
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys

import pytest

from notesctl import VERSION
from notesctl import cli, doctor
from notesctl.cli import build_parser, main, render_markdown_export, show_splash
from notesctl.notes_proto import ATTACHMENT_CHAR
from tests.proto_builders import build_attribute_run, build_note_store_proto
from tests.fixtures import StoreBuilder


EXPECTED_COMMANDS = {
    "selection", "default-location", "reveal", "sync-status", "fetch-attachment", "batch",
    "accounts",
    "add-table",
    "add-tag",
    "append",
    "attach",
    "attachments",
    "capabilities",
    "check",
    "checklist",
    "completion",
    "compose",
    "config",
    "create",
    "delete",
    "doctor",
    "drawing",
    "edit",
    "export",
    "folder-tree",
    "folders",
    "help",
    "highlight",
    "import-markdown",
    "link",
    "link-section",
    "links",
    "locked",
    "mcp",
    "mkfolder",
    "move",
    "notes",
    "onboard",
    "open",
    "paper",
    "paragraph-link",
    "permissions",
    "pin",
    "pinned",
    "prepend",
    "quick-notes",
    "recent",
    "remove-tag",
    "rename",
    "rmfolder",
    "search",
    "show",
    "smart-folder",
    "smart-folders",
    "stats",
    "sync-nudge",
    "sync-push",
    "table",
    "tags",
    "template",
    "transcribe",
    "trash",
    "uncheck",
    "unpin",
    "url-handler",
    "workspace",
}

PUBLIC_TIMEOUT_COMMANDS = {
    "append",
    "create",
    "delete",
    "import-markdown",
    "mkfolder",
    "move",
    "prepend",
    "sync-nudge",
    "sync-push",
}


def _subcommand_parsers(only=None):
    parser = build_parser(only)
    action = next(
        item for item in parser._actions if isinstance(item, argparse._SubParsersAction)
    )
    return action.choices


def test_help_documents_complete_command_surface():
    commands = _subcommand_parsers()
    assert set(commands) == EXPECTED_COMMANDS
    assert all(command.description for command in commands.values())
    for command, parser in commands.items():
        undocumented = [
            action.dest
            for action in parser._actions
            if action.dest != "help" and action.help in {None, argparse.SUPPRESS}
        ]
        assert undocumented == [], f"{command} has undocumented arguments: {undocumented}"


@pytest.mark.parametrize("command", sorted(_subcommand_parsers()))
def test_every_subcommand_help_exits_cleanly_and_shows_common_flags(command, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main([command, "--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert f"usage: notesctl {command}" in help_text
    assert "--json" in help_text
    assert "--private" in help_text


def test_splash_shows_command_overview(monkeypatch, capsys):
    monkeypatch.setattr(
        cli.shutil,
        "get_terminal_size",
        lambda fallback: os.terminal_size((120, 24)),
    )
    show_splash(
        [
            {
                "id": 100,
                "title": "Release notes",
                "folder": "Work",
                "modified": "2026-08-27T15:27:00+02:00",
            }
        ]
    )
    splash = capsys.readouterr().out
    normalized = " ".join(splash.split())
    assert "█████╗  ███████╗██║" in splash
    assert f"v{VERSION}" in splash
    assert "Commands:" in splash
    assert "notesctl recent --limit 5" in splash
    assert 'notesctl search "text"' in splash
    assert "notesctl stats" in splash
    assert "notesctl doctor --verbose" in splash
    assert "Recently Edited (1):" in splash
    assert "Release notes" in splash
    assert "Work" in splash
    assert "Most deep writes need --private" not in normalized
    assert "signed Capability Host" not in normalized
    assert "Compatibility:" not in normalized
    assert "notesctl help <command>" in splash
    assert "\n    notes --" not in splash
    assert "\n    nctl " not in splash


def test_splash_features_only_real_commands():
    parser = build_parser()
    for left, _, right, _ in cli.SPLASH_COMMANDS:
        for featured in (left, right):
            tokens = shlex.split(featured)
            assert tokens[0] == "notesctl"
            parsed = parser.parse_args(tokens[1:])
            assert parsed.command, featured


@pytest.mark.parametrize("columns", [40, 60, 80, 100, 107, 120])
def test_splash_respects_terminal_width(columns, monkeypatch, capsys):
    monkeypatch.setattr(cli.C, "enabled", False)
    monkeypatch.setattr(
        cli.shutil,
        "get_terminal_size",
        lambda fallback: os.terminal_size((columns, 24)),
    )
    cli.show_splash(
        [
            {
                "id": 123456789,
                "title": "😀" * 30 + " A very long recent note title",
                "folder": "研究資料" * 8,
                "modified": "2026-08-27T15:27:00+02:00",
            }
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    assert max(map(cli.display_width, lines)) <= columns


def test_narrow_splash_uses_compact_commands_and_footer(monkeypatch, capsys):
    monkeypatch.setattr(cli.C, "enabled", False)
    monkeypatch.setattr(
        cli.shutil,
        "get_terminal_size",
        lambda fallback: os.terminal_size((60, 24)),
    )

    cli.show_splash()

    splash = capsys.readouterr().out
    assert "    notesctl recent --limit 5" in splash
    assert "  More: notesctl help [command]" in splash
    assert "every command, grouped" not in splash


def test_splash_emphasizes_heading_and_commands(monkeypatch, capsys):
    monkeypatch.setattr(cli.C, "enabled", True)
    monkeypatch.setattr(
        cli.shutil,
        "get_terminal_size",
        lambda fallback: os.terminal_size((120, 24)),
    )

    cli.show_splash()

    splash = capsys.readouterr().out
    assert "\x1b[1m  Commands:\x1b[0m" in splash
    assert "\x1b[1mnotesctl recent --limit 5" in splash
    assert "\x1b[2mRecent notes" in splash


def test_command_groups_cover_every_command_exactly_once():
    grouped = [name for names in cli.COMMAND_GROUPS.values() for name in names]
    assert len(grouped) == len(set(grouped)), "a command is listed in more than one group"
    assert set(grouped) == set(_subcommand_parsers()) - cli.HIDDEN_COMMANDS


def _parser_defaults(parser, seen=None):
    """Every action default in the parser tree, as text."""
    seen = {} if seen is None else seen
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                _parser_defaults(child, seen.setdefault(name, {}))
        else:
            seen[f"{action.dest}:{'/'.join(action.option_strings)}"] = repr(action.default)
    return seen


def test_shared_parser_is_reused_and_running_commands_leaves_it_unchanged(basic_store, capsys):
    # The Capability Host and the MCP server parse every request with this one
    # parser, so a command that altered a default would leak into the next call.
    parser = cli.shared_parser()
    before = json.dumps(_parser_defaults(parser), sort_keys=True)

    for argv in (
        ["notes", "--json", "--limit", "2"],
        ["search", "milk", "--json", "--word-counts"],
        ["paper", "7", "--json", "--allow-svg-loss", "paint-approximation"],
        ["paper", "7", "--json"],
        ["folders", "--tree"],
        ["help", "show", "--json"],
        ["notes", "--no-such-flag", "--json"],
    ):
        main(argv)
    capsys.readouterr()

    assert cli.shared_parser() is parser
    assert json.dumps(_parser_defaults(parser), sort_keys=True) == before
    assert parser.parse_args(["paper", "7"]).allow_svg_loss == []
    assert cli.build_parser() is not parser


def test_a_one_command_parser_matches_that_command_in_the_full_parser(capsys):
    full = _subcommand_parsers()
    for name, command in full.items():
        (alone,) = _subcommand_parsers(name).values()
        assert _parser_defaults(alone, {}) == _parser_defaults(command, {}), name
        assert alone.format_usage() == command.format_usage(), name

    # Help and errors come from the full parser, whatever the short one said.
    for argv in (["show", "--help"], ["show"], ["shwo", "show"], ["--format", "table", "recent", "--limt", "2"]):
        printed = []
        for parse in (cli.shared_parser().parse_args, cli.parse_command_line):
            with pytest.raises(SystemExit):
                parse(argv)
            printed.append(capsys.readouterr())
        assert printed[0] == printed[1] != ("", ""), argv


def test_mcp_parser_accepts_serve_probe_tools_and_install_family():
    mcp = _subcommand_parsers()["mcp"]
    action = next(
        item for item in mcp._actions if isinstance(item, argparse._SubParsersAction)
    )
    names = set(action.choices)
    assert {
        "serve",
        "probe",
        "tools",
        "install",
        "uninstall",
        "status",
        "doctor",
        "config",
    } <= names
    serve = action.choices["serve"]
    flags = {item.dest for item in serve._actions}
    assert "client" in flags
    assert "isolate" in flags


def test_top_level_help_renders_grouped_commands(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    for title in cli.COMMAND_GROUPS:
        assert f"{title}:" in help_text
    # Every command must still be documented in the grouped listing.
    for command in EXPECTED_COMMANDS - cli.HIDDEN_COMMANDS:
        assert f"\n    {command} " in help_text or f"\n    {command}\n" in help_text
    for command in cli.HIDDEN_COMMANDS:
        assert f"\n    {command} " not in help_text and f"\n    {command}\n" not in help_text
    # The flat argparse command dump should be gone.
    assert "positional arguments:" not in help_text


def test_help_command_prints_grouped_reference(capsys):
    assert main(["help"]) == 0
    out = capsys.readouterr().out
    assert "Write through Notes.app (Notes Automation IDs):" in out
    assert "Deep write (UUIDs and exact identifiers; all but compose need --private):" in out
    assert "usage: notesctl" in out


def test_help_command_with_topic_matches_subcommand_help(capsys):
    assert main(["help", "search"]) == 0
    from_help = capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["search", "--help"])
    from_flag = capsys.readouterr().out
    assert from_help.strip() == from_flag.strip()


def test_help_command_suggests_close_matches_for_typos(capsys):
    assert main(["help", "serch"]) == 2
    err = capsys.readouterr().err
    assert "unknown command 'serch'" in err
    assert "search" in err


def test_unknown_command_suggests_close_matches(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["serch"])
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "unknown command 'serch'" in err
    assert "Did you mean: search?" in err
    assert "(choose from" not in err


@pytest.mark.parametrize(
    ("argv", "parent", "suggestion"),
    [
        (["paragraph-link", "cretae"], "paragraph-link", "create"),
        (["template", "valdiate"], "template", "validate"),
        (["smart-folder", "cretae"], "smart-folder", "create"),
    ],
)
def test_direct_nested_command_typos_match_help_suggestions(
    argv,
    parent,
    suggestion,
    capsys,
):
    assert main([*argv, "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "error",
        "code": "unknown_command",
        "message": f"unknown command '{argv[-1]}' under '{parent}'",
        "suggestions": [suggestion],
    }


def test_smart_folder_create_has_direct_nested_help(capsys):
    assert main(["help", "smart-folder", "create", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["topic"] == "smart-folder create"
    assert "--query-json QUERY_JSON" in payload["help"]
    assert "Account name or UUID" in payload["help"]
    assert "Parent folder display name or exact identifier" in payload["help"]
    assert "Requires --private" in payload["help"]


def test_smart_folder_delete_has_direct_nested_help(capsys):
    assert main(["help", "smart-folder", "delete", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["topic"] == "smart-folder delete"
    for field in (
        "--if-title",
        "--if-current-query-json",
        "--if-account-identifier",
        "--if-parent-identifier",
        "--if-root",
        "--dry-run",
        "--if-revision",
        "Requires --private",
        "tombstoneVerified",
    ):
        assert field in payload["help"]


def test_paragraph_link_create_help_documents_positional_order(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["paragraph-link", "create", "--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "Give NOTE first, then text from the paragraph" in help_text
    assert 'notesctl paragraph-link create "Note title" "Unique paragraph text"' in help_text


def test_top_level_help_distinguishes_indeterminate_and_predispatch_host_errors(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    normalized = " ".join(capsys.readouterr().out.split())
    assert "After a write timeout, including broker_command_timeout, inspect Notes before retrying" in normalized
    assert "broker_busy and broker_request_expired mean nothing ran" in normalized


def test_version_flag_matches_package_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"notesctl {VERSION}"


def test_export_help_documents_template_and_asset_workflow(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["export", "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    for expected in [
        "built-in standard-markdown",
        "a template implies Markdown",
        "pass --assets-dir to save generated drawings",
        "notesctl export --note <NOTE_ID> --template standard-markdown",
        "notesctl export --folder Notes --template editorial --output notes.md",
        "notesctl export --folder Notes --export-format html --output notes.html",
    ]:
        assert expected in help_text


def test_template_parent_help_documents_storage_and_export_workflow(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["template", "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "standard-markdown is built in" in help_text
    assert "Library/Application Support/NotesCTL/templates" in help_text
    assert "notesctl template editor" in help_text
    assert "notesctl export --template NAME" in help_text


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("list", "notesctl template list --json"),
        ("show", "notesctl template show standard-markdown"),
        ("validate", "cat template.json | notesctl template validate --json"),
        ("save", "cat template.json | notesctl template save editorial --force --json"),
        ("delete", "notesctl template delete editorial --json"),
        ("editor", "notesctl template editor --no-open --json"),
    ],
)
def test_each_template_action_help_documents_a_complete_workflow(action, expected, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["template", action, "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert expected in help_text


def test_template_editor_help_documents_tailnet_access_key_lifecycle(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["template", "editor", "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    for expected in (
        "--tailnet also serves this run to your own tailnet over HTTPS until it exits",
        "It never uses Funnel, so it is never public",
        "--service-url starts nothing",
        "With --template, the URL opens that saved template. The URL is a credential",
        "a one-off --tailnet run needs a different --tailnet-port",
    ):
        assert expected in help_text


def _editor_tailnet(monkeypatch, tmp_path, *, status, routes=None):
    from notesctl import tailnet

    monkeypatch.setenv("NOTESCTL_TEMPLATE_DIR", str(tmp_path / "templates"))
    monkeypatch.setattr(tailnet, "tailscale_status", lambda: dict(status))
    monkeypatch.setattr(tailnet, "tailscale_path", lambda: tmp_path / "tailscale")
    monkeypatch.setattr(tailnet, "serve_routes", lambda **_kwargs: dict(routes or {}))

    def unexpected(*_args, **_kwargs):
        raise AssertionError("a refused editor run must not change Tailscale Serve")

    monkeypatch.setattr(tailnet, "_run_tailscale", unexpected)


@pytest.mark.parametrize(
    ("status", "routes", "message"),
    [
        (
            {"installed": True, "ready": False},
            None,
            "Tailscale is not ready; open Tailscale and sign in before publishing the editor",
        ),
        (
            {"installed": True, "ready": True, "dnsName": "mac.example.ts.net"},
            {9392: "http://127.0.0.1:9393"},
            "tailnet HTTPS port 9392 already serves http://127.0.0.1:9393",
        ),
    ],
)
def test_template_editor_tailnet_refusal_is_a_json_error(
    monkeypatch, tmp_path, capsys, status, routes, message
):
    _editor_tailnet(monkeypatch, tmp_path, status=status, routes=routes)

    assert main(["template", "editor", "--tailnet", "--no-open", "--json"]) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == "service_unavailable"
    assert payload["message"].startswith(message)
    assert "Traceback" not in captured.err


def test_template_editor_tailnet_refusal_is_one_line_without_json(
    monkeypatch, tmp_path, capsys
):
    _editor_tailnet(monkeypatch, tmp_path, status={"installed": False, "ready": False})

    assert main(["template", "editor", "--tailnet", "--no-open", "--no-color"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == (
        "Tailscale is not ready; open Tailscale and sign in before publishing the editor"
    )


@pytest.mark.parametrize("port", ["0", "65536", "70000"])
def test_template_editor_tailnet_port_must_be_a_tcp_port(port, capsys):
    assert (
        main(["template", "editor", "--tailnet", "--tailnet-port", port, "--json"])
        == 2
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "usage_error"
    assert "--tailnet-port" in payload["message"]


def test_template_editor_accepts_the_highest_tcp_port():
    args = build_parser().parse_args(
        ["template", "editor", "--tailnet", "--tailnet-port", "65535"]
    )
    assert args.tailnet_port == 65535


@pytest.mark.parametrize("command", sorted(PUBLIC_TIMEOUT_COMMANDS))
def test_public_write_help_warns_before_retrying_after_timeout(command, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main([command, "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "After a timeout, inspect Notes before retrying: the write may still finish" in help_text


def test_major_help_surfaces_explain_identifier_and_live_drawing_rules(capsys):
    for command, expected in [
        ("search", "Fields title: body: text: folder: account: tag:"),
        ("search", "Use TERM or --query, not both."),
        ("links", "inline, card, note, and section links"),
        ("links", "--note-id cannot be combined with --account, --folder, or --include-inline"),
        ("paper", "--private, and an existing note's UUID"),
        ("paper", "(--from-svg or --drawing-json, not both)"),
        ("paper", "regular non-symlink UTF-8 files of at most 1 MiB"),
        ("paper", "--analyze-svg takes no NOTE_ID and no other option"),
        ("paper", "SVG becomes editable strokes, not a pixel-exact copy"),
        ("create", "display name/exact identifier (--private)"),
        ("mkfolder", "Parent folder display name or exact identifier (requires --private)"),
        ("import-markdown", "--append-to (a Notes Automation ID, or a note UUID with --private)"),
        ("append", "--private is rejected"),
        ("prepend", "--private is rejected"),
        ("link-section", "--heading or --paragraph-id, not both"),
        ("link-section", "A heading that has none gets one saved first"),
        ("add-tag", "existing ones are left where they are, so a retry is safe"),
        ("remove-tag", "can stay listed in Notes' Tags browser"),
        ("checklist", "Replace existing checklist items while preserving other note content"),
        ("check", "persistedDone"),
        ("uncheck", "persistedDone"),
        ("check", "--index counts from 0 over every checklist item in the note, empty ones included"),
        ("highlight", "entire note text, including its title"),
        ("batch", "A batch is not atomic"),
        ("batch", "pass them back unchanged, with the same operation and --folder"),
    ]:
        with pytest.raises(SystemExit) as exit_info:
            main([command, "--help"])
        assert exit_info.value.code == 0
        help_text = " ".join(capsys.readouterr().out.split())
        assert expected in help_text


def test_tag_and_smart_folder_help_exposes_verified_idempotent_contracts(capsys):
    with pytest.raises(SystemExit) as add_exit:
        main(["add-tag", "--help"])
    assert add_exit.value.code == 0
    add_help = " ".join(capsys.readouterr().out.split())
    for field in (
        "Missing tags are appended at the end",
        "At most 128 tags per call",
        "placementVerified",
        "tokenIdentifiersVerified",
        "nativeTagQueryVerified",
        "committed=true and indeterminate=true",
        "features.nativeTags.available",
    ):
        assert field in add_help

    with pytest.raises(SystemExit) as remove_exit:
        main(["remove-tag", "--help"])
    assert remove_exit.value.code == 0
    remove_help = " ".join(capsys.readouterr().out.split())
    assert "features.nativeTags.available" in remove_help
    assert "removalVerified and nativeTagQueryExcluded" in remove_help

    with pytest.raises(SystemExit) as folder_exit:
        main(["smart-folder", "create", "--help"])
    assert folder_exit.value.code == 0
    folder_help = " ".join(capsys.readouterr().out.split())
    for field in (
        "returns the existing folder",
        "fails before anything changes",
        "--repair-existing with its current query (smartQuery in smart-folders --json) in --if-current-query-json",
        "--account, or --parent (an ordinary folder, not a smart folder)",
        "Smart-folder query JSON schema",
        '"tag":"Coding"',
        "features.smartFolders.available",
    ):
        assert field in folder_help


def test_guarded_write_help_explains_the_attachment_boundary(capsys):
    for command, expected in (
        ("delete", "needs a note without attachments"),
        ("delete", "add --preserve-attachments in both steps"),
        ("compose", "A guarded target must have no attachments"),
        ("compose", "add --preserve-attachments in both steps"),
        ("edit", "A guarded edit needs a note without attachments"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            main([command, "--help"])
        assert exit_info.value.code == 0
        assert expected in " ".join(capsys.readouterr().out.split())


INVALID_READ_ARGUMENT_CASES = [
    pytest.param(
        ["--json", "search", "release", "--query", "title:release"],
        "search requires exactly one query mode",
        id="search-positional-and-boolean",
    ),
    pytest.param(
        ["--json", "search"],
        "search requires exactly one query mode",
        id="search-no-query",
    ),
    pytest.param(
        ["--json", "search", "--query", ""],
        "search requires exactly one query mode",
        id="search-empty-boolean-query",
    ),
    pytest.param(
        ["--json", "attachments", "--first-image"],
        "attachments --first-image requires --note-id",
        id="attachments-first-image-without-note",
    ),
    pytest.param(
        ["--json", "links", "--note-id", "42", "--account", "iCloud"],
        "links --note-id cannot be combined with --account",
        id="links-note-and-account",
    ),
    pytest.param(
        ["--json", "links", "--note-id", "42", "--folder", "Work"],
        "links --note-id cannot be combined with --folder",
        id="links-note-and-folder",
    ),
    pytest.param(
        ["--json", "links", "--note-id", "42", "--include-inline"],
        "links --note-id cannot be combined with --include-inline",
        id="links-note-and-inline-scan",
    ),
    pytest.param(
        ["--json", "paper", "UUID", "--from-svg", "/tmp/a.svg", "--drawing-json", "/tmp/a.json"],
        "paper accepts at most one creation source",
        id="paper-two-creation-sources",
    ),
    pytest.param(
        ["--json", "paper", "UUID", "--from-svg", "/tmp/a.svg", "--svg"],
        "paper creation sources cannot be combined with read-only --svg or --png",
        id="paper-create-and-svg-read",
    ),
    pytest.param(
        ["--json", "paper", "UUID", "--drawing-json", "/tmp/a.json", "--png", "/tmp/a.png"],
        "paper creation sources cannot be combined with read-only --svg or --png",
        id="paper-create-and-png-read",
    ),
    pytest.param(
        ["--json", "paper", "42", "--svg", "--png", "/tmp/a.png"],
        "paper accepts at most one read output",
        id="paper-two-read-outputs",
    ),
]


@pytest.mark.parametrize(("argv", "expected_message"), INVALID_READ_ARGUMENT_CASES)
def test_invalid_read_arguments_are_structured_before_store_open(
    argv,
    expected_message,
    monkeypatch,
    capsys,
):
    def forbidden_store(*_args, **_kwargs):
        raise AssertionError("invalid input opened the Notes store")

    monkeypatch.setattr(cli, "NotesStore", forbidden_store)

    assert cli.main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert expected_message in payload["message"]


def test_markdown_export_renderer():
    markdown = render_markdown_export(
        [
            {
                "id": 1,
                "title": "Title",
                "folder": "Notes",
                "modified": "2026-07-07T12:00:00+02:00",
                "body": "Body",
                "attachments": [],
            }
        ]
    )
    assert markdown.startswith("# Title\n\n- ID: 1")
    assert markdown.endswith("Body\n")


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("markdown", "# Title\n\nBody"),
        ("markdown", "Title\nBody"),
        ("body", "Title\nBody"),
    ],
)
def test_markdown_export_prints_the_title_once(field, text):
    note = {"id": 1, "title": "Title", "folder": "Notes", "modified": "", "attachments": [], field: text}

    markdown = render_markdown_export([note])

    assert markdown.count("Title") == 1
    assert markdown.startswith("# Title\n\n- ID: 1")
    assert markdown.endswith("\n\nBody\n")


def test_markdown_export_keeps_a_first_line_that_is_not_the_title():
    note = {"id": 1, "title": "Title", "folder": "Notes", "modified": "", "attachments": [],
            "markdown": "# Titles differ\n\nBody"}

    assert "# Titles differ\n\nBody" in render_markdown_export([note])


def test_markdown_export_can_leave_out_the_note_details(basic_store, capsys):
    note = {"id": 1, "title": "Title", "folder": "Notes", "modified": "", "attachments": [], "markdown": "# Title\n\nBody"}
    assert render_markdown_export([note], header=False) == "# Title\n\nBody\n"

    assert main(["export", "--note", "1", "--export-format", "html", "--no-header"]) == 1
    assert "--no-header requires --export-format markdown" in capsys.readouterr().err


def test_no_args_shows_five_recent_notes(monkeypatch, capsys):
    recent = [
        {
            "id": index,
            "title": f"Recent {index}",
            "folder": "Notes",
            "modified": "2026-08-27T15:27:00+02:00",
        }
        for index in range(1, 6)
    ]
    monkeypatch.setattr(cli, "_load_splash_recent_notes", lambda _parser: (recent, False))

    assert main([]) == 0
    captured = capsys.readouterr()
    assert f"v{VERSION}" in captured.out
    assert "Recently Edited (5):" in captured.out
    assert all(f"Recent {index}" in captured.out for index in range(1, 6))
    assert captured.err == ""


def test_no_args_handles_recent_notes_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_load_splash_recent_notes", lambda _parser: ([], True))

    assert main([]) == 0
    captured = capsys.readouterr()
    assert "Recently Edited:" in captured.out
    assert "Unavailable — run notesctl doctor." in captured.out
    assert captured.err == ""


def test_splash_recent_loader_reads_five_from_fixture(basic_store, monkeypatch):
    monkeypatch.setattr(cli.read_broker_mod, "routing_available", lambda: False)

    notes, unavailable = cli._load_splash_recent_notes(build_parser())

    assert unavailable is False
    assert len(notes) == 5
    assert notes == sorted(notes, key=lambda note: note["modified"], reverse=True)


def test_splash_recent_loader_uses_capability_host(monkeypatch):
    payload = [
        {
            "id": 1,
            "title": "Hosted",
            "folder": "Notes",
            "modified": "2026-08-27T15:27:00+02:00",
        }
    ]
    called = []

    monkeypatch.setattr(cli.read_broker_mod, "can_fallback_for_store", lambda _args: True)
    monkeypatch.setattr(cli.read_broker_mod, "force_requested", lambda: False)
    monkeypatch.setattr(cli.read_broker_mod, "routing_available", lambda: True)

    def fake_execute(argv, *, timeout):
        called.append((argv, timeout))
        print(json.dumps(payload))
        return 0

    monkeypatch.setattr(cli.read_broker_mod, "execute", fake_execute)

    notes, unavailable = cli._load_splash_recent_notes(build_parser())

    assert unavailable is False
    assert notes == payload
    assert called == [
        (["recent", "--limit", "5", "--json", "--no-color"], 10.0)
    ]


def test_splash_recent_loader_handles_capability_host_failure(monkeypatch):
    monkeypatch.setattr(cli.read_broker_mod, "can_fallback_for_store", lambda _args: True)
    monkeypatch.setattr(cli.read_broker_mod, "force_requested", lambda: False)
    monkeypatch.setattr(cli.read_broker_mod, "routing_available", lambda: True)

    def failed_execute(_argv, *, timeout):
        assert timeout == 10.0
        raise cli.read_broker_mod.ReadBrokerError("host unavailable")

    monkeypatch.setattr(cli.read_broker_mod, "execute", failed_execute)

    assert cli._load_splash_recent_notes(build_parser()) == ([], True)


def test_splash_recent_loader_handles_direct_store_failure(monkeypatch):
    monkeypatch.setattr(cli.read_broker_mod, "routing_available", lambda: False)

    class FailedStore:
        def __enter__(self):
            raise OSError("store unavailable")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(cli, "NotesStore", FailedStore)

    assert cli._load_splash_recent_notes(build_parser()) == ([], True)


def _route_to_capability_host(monkeypatch, *, route):
    monkeypatch.setattr(cli.read_broker_mod, "can_fallback_for_store", lambda _args: True)
    monkeypatch.setattr(cli.read_broker_mod, "force_requested", lambda: route == "forced")
    monkeypatch.setattr(cli.read_broker_mod, "routing_available", lambda: False)
    if route == "fallback":

        def store_access_denied(_args):
            raise cli.NotesStoreAccessError("Notes store access was denied")

        monkeypatch.setattr(cli, "run_command", store_access_denied)

    def unexpected_execute(_argv, **_kwargs):
        raise AssertionError("an output planning failure must stop before dispatch")

    monkeypatch.setattr(cli.read_broker_mod, "execute", unexpected_execute)


@pytest.mark.parametrize("route", ["forced", "fallback"])
def test_hosted_output_parent_creation_failure_reports_json(
    route, monkeypatch, tmp_path, capsys
):
    _route_to_capability_host(monkeypatch, route=route)
    real_mkdir = os.mkdir

    def refuse_owned_directories(path, mode=0o777, *, dir_fd=None):
        if dir_fd is None:
            return real_mkdir(path, mode)
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), path)

    monkeypatch.setattr(os, "mkdir", refuse_owned_directories)
    destination = tmp_path / "locked" / "drawing.png"

    assert main(["paper", "1", "--png", str(destination), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert payload["message"].startswith(
        f"could not create output directory {str(destination.parent)!r}"
    )
    assert not destination.parent.exists()


@pytest.mark.parametrize("route", ["forced", "fallback"])
def test_hosted_output_planning_os_error_reports_json(route, monkeypatch, capsys):
    import notesctl.output_capability_plan as output_plan_mod

    _route_to_capability_host(monkeypatch, route=route)

    def failed_planning(_argv, _args, bundle):
        bundle.close()
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(output_plan_mod, "plan_output_destinations", failed_planning)

    assert main(["paper", "1", "--png", "drawing.png", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "error",
        "code": "os_error",
        "message": f"[Errno {errno.EIO}] {os.strerror(errno.EIO)}",
    }


def test_no_args_prints_static_splash_before_loading_recent(monkeypatch):
    events = []
    monkeypatch.setattr(cli, "show_splash", lambda: events.append("splash"))
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "flush", lambda: events.append("flush"))
    monkeypatch.setattr(
        cli,
        "_load_splash_recent_notes",
        lambda _parser: (events.append("load") or [], False),
    )
    monkeypatch.setattr(
        cli,
        "_print_splash_recent",
        lambda *_args, **_kwargs: events.append("recent"),
    )

    assert main([]) == 0
    assert events == ["splash", "flush", "load", "recent", "flush"]


def test_no_args_handles_broken_pipe_during_final_flush(monkeypatch):
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "w") as stdout:
        with monkeypatch.context() as patch:
            patch.setattr(cli.sys, "stdout", stdout)
            patch.setattr(cli, "show_splash", lambda: print("Splash"))
            patch.setattr(cli, "_load_splash_recent_notes", lambda _parser: ([], False))
            patch.setattr(cli, "_print_splash_recent", lambda *_args, **_kwargs: print("Recent"))
            assert main([]) == 0
            stdout.flush()


def test_no_args_pipe_to_head_does_not_report_broken_pipe(basic_store):
    env = os.environ.copy()
    env["NOTESCTL_CAPABILITY_HOST"] = "direct"
    process = subprocess.Popen(
        [str(Path(__file__).parents[1] / "bin" / "notesctl"), "--no-color"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    process.stdout.readline()
    process.stdout.close()
    stderr = process.stderr.read()
    return_code = process.wait(timeout=10)

    assert return_code == 0, stderr
    assert "BrokenPipeError" not in stderr


def test_splash_recent_empty_state(capsys):
    cli._print_splash_recent([], columns=80, unavailable=False)
    output = capsys.readouterr().out
    assert "Recently Edited (0):" in output
    assert "No notes found." in output


def test_splash_recent_limits_rows_and_never_prints_bodies(capsys):
    notes = [
        {
            "id": index,
            "title": f"Recent {index}",
            "folder": "Notes",
            "modified": "2026-08-27T15:27:00+02:00",
            "body": "BODY-SENTINEL",
            "bodyPreview": "PREVIEW-SENTINEL",
        }
        for index in range(1, 7)
    ]

    cli._print_splash_recent(notes, columns=107, unavailable=False)
    output = capsys.readouterr().out
    assert "Recently Edited (5):" in output
    assert all(f"Recent {index}" in output for index in range(1, 6))
    assert "Recent 6" not in output
    assert "BODY-SENTINEL" not in output
    assert "PREVIEW-SENTINEL" not in output


def test_splash_recent_flattens_multiline_metadata(capsys):
    cli._print_splash_recent(
        [
            {
                "id": 1,
                "title": "Title\nwith\ttabs",
                "folder": "Folder\nname",
                "modified": "not\ta\ndate",
            }
        ],
        columns=107,
        unavailable=False,
    )

    output = capsys.readouterr().out
    assert "Title with tabs" in output
    assert "Folder name" in output
    assert "not a date" in output


def test_json_no_args_never_loads_recent_notes(monkeypatch, capsys):
    def forbidden_loader(_parser):
        raise AssertionError("JSON no-command output must remain store-free")

    monkeypatch.setattr(cli, "_load_splash_recent_notes", forbidden_loader)

    assert main(["--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "command_required"


@pytest.mark.parametrize(
    ("is_tty", "no_color_env", "term", "flag", "expects_ansi"),
    [
        (True, False, "xterm-256color", False, True),
        (False, False, "xterm-256color", False, False),
        (True, True, "xterm-256color", False, False),
        (True, False, "xterm-256color", True, False),
        (True, False, "dumb", False, False),
    ],
)
def test_no_args_color_policy(
    is_tty,
    no_color_env,
    term,
    flag,
    expects_ansi,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(cli, "_load_splash_recent_notes", lambda _parser: ([], False))
    monkeypatch.setattr(cli.C, "enabled", False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: is_tty)
    if no_color_env:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", term)

    assert main(["--no-color"] if flag else []) == 0
    captured = capsys.readouterr()
    assert ("\x1b[" in captured.out) is expects_ansi
    assert captured.err == ""


def test_doctor_summary_checks_only_schema_and_host(basic_store, monkeypatch, capsys):
    import sqlite3

    connect = sqlite3.connect
    reads = set()

    def observe(path, **kwargs):
        assert path == basic_store.as_uri() + "?mode=ro"
        conn = connect(path, **kwargs)

        def authorize(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ:
                reads.add(table)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(sqlite3, "connect", observe)
    host = {
        "available": True, "ready": True, "fullReady": False,
        "permissions": {
            "fullDiskAccess": "authorized", "automation": "targetNotRunning",
            "speechRecognition": "denied",
        },
    }
    monkeypatch.setattr(doctor.read_broker, "status", lambda: host)
    monkeypatch.setattr(doctor.url_handler, "capability_host_status", lambda: {"installed": True})
    monkeypatch.setattr(doctor.resilient_links, "status", lambda: pytest.fail("verbose probe"))
    assert main(["doctor", "--json"]) == 0
    assert reads == {"sqlite_master"}
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "status": "ok",
        "capabilityHost": {
            "ready": True, "fullReady": False,
            "permissions": {"fullDiskAccess": True, "automation": None, "speechRecognition": False},
            "hint": "Open Notes and run notesctl doctor again to check Automation.",
        },
    }
    host["permissions"].update(
        automation="authorized", speechRecognition="authorized", fullDiskAccessScope="full"
    )
    host["fullReady"] = True
    assert main(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "Fully ready: yes" in output and "Notes data: Full Disk Access" in output
    assert "Hint:" not in output
    # On macOS 27.3 a Choose Folders grant for the Notes folder alone is enough.
    host["permissions"]["fullDiskAccessScope"] = "folders"
    assert main(["doctor"]) == 0
    assert "Notes data: Choose Folders (Notes folder)" in capsys.readouterr().out
    assert main(["doctor", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["capabilityHost"]["fullDiskAccessScope"] == "folders"
    # Without Notes' app folder the host can't tell the two methods apart.
    del host["permissions"]["fullDiskAccessScope"]
    assert main(["doctor"]) == 0
    assert "Notes data: yes" in capsys.readouterr().out


def test_global_json_flag_survives_subcommand(capsys):
    # doctor exits 1 when the store is unreadable (no FDA) and 0 when ok; either
    # way the global --json flag must reach the subcommand and emit JSON.
    rc = main(["--json", "doctor"])
    out = capsys.readouterr().out
    assert rc in {0, 1}
    assert json.loads(out)["status"] in {"ok", "error"}


def test_doctor_reports_damaged_plists_instead_of_crashing(tmp_path, monkeypatch, capsys):
    # Truncated XML makes plistlib raise ExpatError, which is neither an
    # OSError nor an InvalidFileException.
    complete = plistlib.dumps({"Label": "net.macstories.notesctl.editor", "RunAtLoad": True})
    truncated = complete[: complete.index(b"</string>") + len(b"</string>")]
    metadata = tmp_path / "Notes.app/Contents/Resources/Metadata.appintents"
    metadata.mkdir(parents=True)
    (metadata / "extract.actionsdata").write_bytes(truncated)
    monkeypatch.setattr(doctor, "notes_app_path", lambda: tmp_path / "Notes.app")
    link_service = tmp_path / "NotesCTL Link Service.app"
    (link_service / "Contents").mkdir(parents=True)
    (link_service / "Contents/Info.plist").write_bytes(truncated)
    monkeypatch.setenv("NOTESCTL_LINK_SERVICE_APP", str(link_service))
    for variable in (
        "NOTESCTL_RESOLVER_LAUNCH_AGENT",
        "NOTESCTL_EDITOR_LAUNCH_AGENT",
    ):
        agent = tmp_path / f"{variable.lower()}.plist"
        agent.write_bytes(truncated)
        monkeypatch.setenv(variable, str(agent))

    rc = main(["--json", "doctor", "--verbose"])

    report = json.loads(capsys.readouterr().out)
    assert rc in {0, 1}
    assert report["appIntents"]["exists"] is True
    assert report["appIntents"]["actionCount"] == 0
    assert report["linkService"]["bundleIdentifier"] is None
    assert report["resilientLinks"]["launchAgent"]["loaded"] is False
    assert report["templateEditorService"]["launchAgent"]["loaded"] is False


def test_folders_json_from_fixture(basic_store, capsys):
    assert main(["--json", "folders"]) == 0
    folders = json.loads(capsys.readouterr().out)
    names = {f["name"] for f in folders}
    assert {"Notes", "Projects", "Sub", "Recent"} <= names


def test_quick_notes_command(basic_store, capsys):
    assert main(["--json", "quick-notes"]) == 0
    notes = json.loads(capsys.readouterr().out)
    assert any(n["title"] == "Quick Scratch" for n in notes)


def test_notes_since_flag_filters(basic_store, capsys):
    assert main(["--json", "notes", "--since", "2020-01-01"]) == 0
    notes = json.loads(capsys.readouterr().out)
    assert any(n["title"] == "Welcome" for n in notes)

    assert main(["--json", "notes", "--since", "2030-01-01"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_recent_since_returns_only_newer_notes(basic_store, capsys):
    # Every fixture note is modified at 2023-11-14T22:15:00Z except
    # Quick Scratch at 22:21:40Z.
    assert main(["--json", "recent", "--since", "2023-11-14T22:16:00+00:00"]) == 0
    notes = json.loads(capsys.readouterr().out)
    assert [n["title"] for n in notes] == ["Quick Scratch"]


def test_notes_since_invalid_value_is_structured_error(basic_store, capsys):
    assert main(["--json", "notes", "--since", "not-a-date"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "error"
    assert "ISO-8601" in out["message"]


def test_trash_command(basic_store, capsys):
    assert main(["--json", "trash"]) == 0
    notes = json.loads(capsys.readouterr().out)
    assert any(n["title"] == "Recently Deleted Item" for n in notes)
    assert all(n["title"] != "Deleted Draft" for n in notes)


def test_trash_all_includes_tombstoned(basic_store, capsys):
    assert main(["--json", "trash", "--all"]) == 0
    notes = json.loads(capsys.readouterr().out)
    titles = {n["title"] for n in notes}
    assert "Recently Deleted Item" in titles
    assert "Deleted Draft" in titles
    assert any(n.get("tombstoned") for n in notes)


def test_locked_command(basic_store, capsys):
    assert main(["--json", "locked"]) == 0
    notes = json.loads(capsys.readouterr().out)
    assert any(n["title"] == "Secrets" for n in notes)


def test_links_account_command(basic_store, capsys):
    assert main(["--json", "links"]) == 0
    links = json.loads(capsys.readouterr().out)
    assert any(link["url"].startswith("https://") for link in links)


def test_smart_folders_decode_filters(basic_store, capsys):
    assert main(["--json", "smart-folders"]) == 0
    folders = json.loads(capsys.readouterr().out)
    recent = next(f for f in folders if f["name"] == "Recent")
    assert recent.get("match") in {"all", "any", "none"}
    assert isinstance(recent.get("filters"), list)


def test_open_deep_link(basic_store, capsys):
    note_id = _welcome_id(capsys)
    assert main(["--json", "open", str(note_id)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["deepLink"].startswith("applenotes://showNote?identifier=")


def test_export_html(basic_store, capsys):
    assert main(["--json", "export", "--export-format", "html"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["format"] == "html"
    assert "<!DOCTYPE html>" in out["html"]


def test_add_tag_requires_private(basic_store, capsys):
    rc = main(["--json", "add-tag", "note-uuid", "work"])
    assert rc == 1
    assert "message" in json.loads(capsys.readouterr().out)


def test_show_wrap(basic_store, capsys):
    note_id = _welcome_id(capsys)
    assert main(["show", str(note_id), "--wrap", "20"]) == 0
    capsys.readouterr()


def test_plain_show_prints_tags_mentions_and_note_links_as_their_text(tmp_path, monkeypatch, capsys):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-plain-show")
    folder = builder.add_folder("Notes", account)
    target = builder.add_note("Plan v2", folder, account, body="Target")
    target_uuid = "36DA44A5-3AD7-43A8-BC4B-107EE4082607"
    builder.conn.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZIDENTIFIER=? WHERE Z_PK=?", (target_uuid, target))
    tokens = [
        ("A1B2C3D4-E5F6-7890-ABCD-EF1234567890", "hashtag", "#travel", "travel"),
        ("B2C3D4E5-F6A7-8901-BCDE-F12345678901", "mention", "@Editor", "contact-editor"),
        ("C3D4E5F6-A7B8-9012-CDEF-123456789012", "link", "Plan v1", f"applenotes://showNote?identifier={target_uuid}"),
    ]
    image_id = "D4E5F6A7-B8C9-0123-DEF1-234567890123"
    text = f"See {ATTACHMENT_CHAR} with {ATTACHMENT_CHAR} in {ATTACHMENT_CHAR}\n{ATTACHMENT_CHAR}\nEnd"
    runs = [
        build_attribute_run(4),
        build_attribute_run(1, attachment_id=tokens[0][0], attachment_uti=f"com.apple.notes.inlinetextattachment.{tokens[0][1]}"),
        build_attribute_run(6),
        build_attribute_run(1, attachment_id=tokens[1][0], attachment_uti=f"com.apple.notes.inlinetextattachment.{tokens[1][1]}"),
        build_attribute_run(4),
        build_attribute_run(1, attachment_id=tokens[2][0], attachment_uti=f"com.apple.notes.inlinetextattachment.{tokens[2][1]}"),
        build_attribute_run(1),
        build_attribute_run(1, attachment_id=image_id, attachment_uti="public.jpeg"),
        build_attribute_run(4),
    ]
    note_id = builder.add_note("Chips", folder, account, body=gzip.compress(build_note_store_proto(text, runs)))
    for identifier, kind, alt_text, token in tokens:
        builder.add_inline_token(
            note_id, uti=f"com.apple.notes.inlinetextattachment.{kind}", alt_text=alt_text, token=token, identifier=identifier
        )
    builder.commit()
    builder.close()
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(db))
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)

    assert main(["--no-color", "show", str(note_id)]) == 0
    out = capsys.readouterr().out

    # The link reads as its target's current title; the image stays a placeholder.
    assert "See #travel with @Editor in Plan v2\n[attachment]\nEnd" in out


def test_plain_show_keeps_typed_placeholder_text_beside_real_tokens():
    token = {"attachmentMarker": True, "attachmentUti": "com.apple.notes.inlinetextattachment.hashtag"}
    image = {"attachmentMarker": True, "attachmentUti": "public.jpeg"}
    note = {
        # The user typed the first "[attachment]"; the next two are a tag and an image.
        "body": "Use [attachment] with [attachment] \n\n[attachment]\nEnd",
        "blocks": [
            {"runs": [{"text": "Use [attachment] with "}, {"text": "#travel", **token}, {"text": " "}]},
            {"runs": [{"text": "[attachment]", **image}]},
            {"runs": [{"text": "End  "}, {"text": " "}]},
        ],
    }

    assert cli._body_with_token_text(note) == "Use [attachment] with #travel \n\n[attachment]\nEnd"


def test_plain_show_reads_tokens_after_whitespace_the_body_trimmed_away():
    token = {"attachmentMarker": True, "attachmentUti": "com.apple.notes.inlinetextattachment.hashtag"}
    note = {
        # The stored text began with separately formatted spaces and a blank line of spaces.
        "body": "Read [attachment] now",
        "blocks": [
            {"runs": [{"text": "   "}]},
            {"runs": [{"text": "  "}, {"text": " Read "}, {"text": "#travel", **token}, {"text": " now"}]},
        ],
    }

    assert cli._body_with_token_text(note) == "Read #travel now"


def test_plain_show_reads_tokens_beside_a_soft_line_break():
    token = {"attachmentMarker": True, "attachmentUti": "com.apple.notes.inlinetextattachment.hashtag"}
    note = {
        "body": "Milk\nwhole [attachment]\nEggs",
        "blocks": [
            {"runs": [{"text": "Milk"}, {"text": "\n"}, {"text": "whole "}, {"text": "#shop", **token}]},
            {"runs": [{"text": "Eggs"}]},
        ],
    }

    assert cli._body_with_token_text(note) == "Milk\nwhole #shop\nEggs"


def test_plain_show_keeps_a_body_its_blocks_do_not_explain():
    note = {"body": "Alpha [attachment]", "blocks": [{"runs": [{"text": "Something else"}]}]}

    assert cli._body_with_token_text(note) == note["body"]


def _welcome_id(capsys):
    assert main(["--json", "notes"]) == 0
    notes = json.loads(capsys.readouterr().out)
    return next(n["id"] for n in notes if n["title"] == "Welcome")


def test_attachments_first_image_reports_the_notes_lead_visual(basic_store, capsys):
    note_id = _welcome_id(capsys)
    assert main(["--json", "attachments", "--note-id", str(note_id), "--first-image"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["kind"] == "image"
    assert first["identifier"] == "att-welcome"
    assert first["path"].endswith("att-welcome")
    assert first["previewPath"] is None


def test_attachments_first_image_is_null_without_one(basic_store, capsys):
    assert main(["--json", "notes"]) == 0
    notes = json.loads(capsys.readouterr().out)
    voice_id = next(n["id"] for n in notes if n["title"] == "Voice Memo")
    assert main(["--json", "attachments", "--note-id", str(voice_id), "--first-image"]) == 0
    assert json.loads(capsys.readouterr().out) is None


def test_attachments_first_image_exports_the_asset(basic_store, tmp_path, capsys):
    note_id = _welcome_id(capsys)
    dest = tmp_path / "hero"
    assert main(
        ["--json", "attachments", "--note-id", str(note_id), "--first-image", "--export-dir", str(dest)]
    ) == 0
    first = json.loads(capsys.readouterr().out)
    exported = Path(first["exportedTo"])
    assert exported.parent == dest
    assert exported.read_bytes() == b"welcome-image-bytes"


def test_table_reports_tables_in_body_order(tmp_path, monkeypatch, capsys):
    # Attachments are listed newest first, and table rows carry no identifier,
    # so the note's first table must still come first.
    import gzip

    from tests.proto_builders import encode_table

    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    builder.conn.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZMERGEABLEDATA1 BLOB")
    acct = builder.add_account(identifier="acct-tables")
    folder = builder.add_folder("Notes", acct)
    uti = "com.apple.notes.table"
    body = gzip.compress(
        build_note_store_proto(
            f"{ATTACHMENT_CHAR}\n{ATTACHMENT_CHAR}",
            [
                build_attribute_run(1, attachment_id="T-FIRST", attachment_uti=uti),
                build_attribute_run(1),
                build_attribute_run(1, attachment_id="T-SECOND", attachment_uti=uti),
            ],
        )
    )
    note_id = builder.add_note("Two tables", folder, acct, body=body)
    for identifier, cell in (("T-FIRST", "first"), ("T-SECOND", "second")):
        table_id = builder.add_attachment(note_id, uti=uti, filename="", identifier=identifier)
        builder.conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZMERGEABLEDATA1=? WHERE Z_PK=?",
            (encode_table([[cell]]), table_id),
        )
    builder.commit()
    builder.close()
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(db))
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)

    assert main(["--json", "table", str(note_id)]) == 0
    tables = json.loads(capsys.readouterr().out)["tables"]
    assert [table["rows"] for table in tables] == [[["first"]], [["second"]]]


def test_attachments_first_image_export_labels_a_preview_only_asset(tmp_path, monkeypatch, capsys):
    """When only the thumbnail is on disk, say so instead of passing it off as the image.

    An image whose asset was never downloaded still has a rendered preview, and
    `paths` holds it. Exporting must copy exactly the file `path` reported and
    name what it was, so a caller building a hero image is never handed a
    200x200 thumbnail it believes is the original.
    """
    import gzip

    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-preview-only")
    folder = builder.add_folder("Notes", acct)
    body = gzip.compress(
        build_note_store_proto(
            ATTACHMENT_CHAR,
            [build_attribute_run(1, attachment_id="NOT-DOWNLOADED", attachment_uti="public.jpeg")],
        )
    )
    note_id = builder.add_note("Undownloaded", folder, acct, body=body)
    builder.add_attachment(
        note_id, uti="public.jpeg", filename="photo.jpg", identifier="NOT-DOWNLOADED"
    )
    preview = builder.add_preview_asset(
        "acct-preview-only", "NOT-DOWNLOADED", asset_bytes=b"thumbnail-bytes"
    )
    builder.commit()
    builder.close()
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(db))
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)

    dest = tmp_path / "hero"
    assert main(
        ["--json", "attachments", "--note-id", str(note_id), "--first-image", "--export-dir", str(dest)]
    ) == 0
    first = json.loads(capsys.readouterr().out)

    assert first["kind"] == "image"
    # The only file on disk is the rendition, so that is what `path` names...
    assert first["path"] == str(preview)
    assert first["previewPath"] == str(preview)
    # ...and the export copies exactly it, labeled for what it is.
    assert first["exportedKind"] == "preview"
    exported = Path(first["exportedTo"])
    assert exported.parent == dest
    assert exported.read_bytes() == b"thumbnail-bytes"


def test_attachments_first_image_export_labels_a_real_asset(basic_store, tmp_path, capsys):
    note_id = _welcome_id(capsys)
    assert main(
        ["--json", "attachments", "--note-id", str(note_id), "--first-image", "--export-dir", str(tmp_path / "hero")]
    ) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["exportedKind"] == "asset"
    assert Path(first["exportedTo"]).read_bytes() == b"welcome-image-bytes"


def _gallery_note(tmp_path, monkeypatch, *filenames):
    """A note whose one body attachment is a gallery holding ``filenames``."""
    import gzip

    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-gallery-export")
    folder = builder.add_folder("Notes", acct)
    body = gzip.compress(
        build_note_store_proto(
            ATTACHMENT_CHAR,
            [build_attribute_run(1, attachment_id="GALLERY", attachment_uti="com.apple.notes.gallery")],
        )
    )
    note_id = builder.add_note("Trip photos", folder, acct, body=body)
    gallery = builder.add_attachment(
        note_id, uti="com.apple.notes.gallery", filename="", identifier="GALLERY", file_size=0
    )
    for index, filename in enumerate(filenames, start=1):
        builder.add_attachment_with_asset(
            note_id,
            "acct-gallery-export",
            uti="public.jpeg",
            filename=filename,
            identifier=f"GALLERY-{index}",
            media_identifier=f"media-gallery-{index}",
            asset_bytes=f"{filename}-bytes".encode(),
            layout="modern",
            parent_attachment_id=gallery,
        )
    builder.commit()
    builder.close()
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(db))
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    return note_id


def test_attachments_first_image_exports_a_gallery_lead_image(tmp_path, monkeypatch, capsys):
    note_id = _gallery_note(tmp_path, monkeypatch, "one.jpg")
    dest = tmp_path / "hero"
    assert main(
        ["--json", "attachments", "--note-id", str(note_id), "--first-image", "--export-dir", str(dest)]
    ) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["identifier"] == "GALLERY-1"
    assert first["exportedKind"] == "asset"
    assert Path(first["exportedTo"]).read_bytes() == b"one.jpg-bytes"


def test_attachments_export_dir_exports_every_gallery_image(tmp_path, monkeypatch, capsys):
    note_id = _gallery_note(tmp_path, monkeypatch, "one.jpg", "two.jpg")
    dest = tmp_path / "out"
    assert main(["--json", "attachments", "--note-id", str(note_id), "--export-dir", str(dest)]) == 0
    rows = json.loads(capsys.readouterr().out)
    # The gallery has no file of its own; its images follow it and are copied.
    assert [(row["identifier"], row["exportedTo"] is not None) for row in rows] == [
        ("GALLERY", False),
        ("GALLERY-1", True),
        ("GALLERY-2", True),
    ]
    assert sorted(path.read_bytes() for path in dest.iterdir()) == [b"one.jpg-bytes", b"two.jpg-bytes"]


def test_attachments_list_reports_preview_and_asset_paths(basic_store, capsys):
    note_id = _welcome_id(capsys)
    assert main(["--json", "attachments", "--note-id", str(note_id)]) == 0
    attachments = {att["identifier"]: att for att in json.loads(capsys.readouterr().out)}
    assert attachments["att-welcome"]["assetPaths"] == attachments["att-welcome"]["paths"]
    assert attachments["att-welcome"]["previewPath"] is None
    assert attachments["att-link-card"]["previewPath"] is None


def test_word_counts_flag_adds_counts_to_listings(basic_store, capsys):
    assert main(["--json", "notes"]) == 0
    assert all("wordCount" not in note for note in json.loads(capsys.readouterr().out))

    assert main(["--json", "notes", "--word-counts"]) == 0
    counted = json.loads(capsys.readouterr().out)
    assert all("wordCount" in note for note in counted)

    assert main(["notes", "--word-counts", "--format", "table"]) == 0
    assert "Words" in capsys.readouterr().out


def test_word_counts_flag_controls_positional_search_count_keys(basic_store, capsys):
    assert main(["--json", "search", "Welcome"]) == 0
    plain = json.loads(capsys.readouterr().out)
    assert len(plain) == 1
    assert "wordCount" not in plain[0]
    assert "charCount" not in plain[0]
    assert plain[0]["bodyPreview"]
    assert plain[0]["textDecoded"] is True

    assert main(["--json", "search", "Welcome", "--word-counts"]) == 0
    counted = json.loads(capsys.readouterr().out)
    assert counted[0]["wordCount"] > 0
    assert counted[0]["charCount"] > 0


def test_search_query_new_facets_from_cli(basic_store, capsys):
    assert main(["--json", "search", "--query", "has:image"]) == 0
    assert [n["title"] for n in json.loads(capsys.readouterr().out)] == ["Welcome"]

    assert main(["--json", "search", "--query", "quicknote"]) == 0
    assert [n["title"] for n in json.loads(capsys.readouterr().out)] == ["Quick Scratch"]

    assert main(["--json", "search", "--query", "has:audio AND words:>0", "--word-counts"]) == 0
    audio = json.loads(capsys.readouterr().out)
    assert [n["title"] for n in audio] == ["Voice Memo"]
    assert audio[0]["wordCount"] > 0


@pytest.mark.parametrize("argv", [["--json", "help"], ["help"]], ids=["json", "plain"])
def test_closed_stdout_pipe_exits_quietly(argv, monkeypatch, tmp_path, capsys):
    import sys

    sink = open(tmp_path / "stdout", "w")

    class ClosedPipe:
        def write(self, _text):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

        def fileno(self):
            return sink.fileno()

        def isatty(self):
            return False

    pipe = ClosedPipe()
    monkeypatch.setattr(sys, "stdout", pipe)
    monkeypatch.setattr(sys, "__stdout__", pipe)
    try:
        assert main(argv) == 1
    finally:
        sink.close()
    assert capsys.readouterr().err == ""


def test_help_json_carries_no_ansi_even_on_a_color_terminal(monkeypatch, capsys):
    import _colorize

    # Python 3.14 argparse colors help whenever this says the terminal can.
    monkeypatch.setattr(_colorize, "can_colorize", lambda *args, **kwargs: True)
    pending = [build_parser()]
    seen = 0
    while pending:
        current = pending.pop()
        seen += 1
        assert getattr(current, "color", False) is False
        assert "\x1b" not in current.prog
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                pending.extend(action.choices.values())
    assert seen > 50
    assert main(["help", "config", "--json"]) == 0
    assert "\x1b" not in json.loads(capsys.readouterr().out)["help"]


@pytest.mark.parametrize(
    ("code", "indeterminate"),
    [("read_broker_unavailable", True), ("broker_command_timeout", True), ("broker_busy", False)],
)
def test_a_lost_hosted_write_is_reported_as_maybe_saved(
    monkeypatch, capsys, code, indeterminate
):
    # The host may have created the note before the connection dropped; a
    # caller that retries would make a second one.
    monkeypatch.setattr(cli.read_broker_mod, "can_fallback_for_store", lambda _args: True)
    monkeypatch.setattr(cli.read_broker_mod, "force_requested", lambda: True)

    def lost(_argv, _args):
        raise cli.read_broker_mod.ReadBrokerError("could not reach Capability Host", code=code)

    monkeypatch.setattr(cli, "_run_in_host", lost)

    assert cli.main(["--json", "create", "--title", "T", "--body", "B"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == code
    assert payload.get("indeterminate", False) is indeterminate


_HOSTILE_ATTACHMENT_NAMES = [
    ".zshenv",
    "a\\b.png",
    "x‮txt.command",
    "--help",
    "nul\x00.txt",
    "y" * 300 + ".txt",
]


def _named_attachments_note(tmp_path, monkeypatch, names, account="acct-names"):
    db = tmp_path / "store" / "NoteStore.sqlite"
    db.parent.mkdir()
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier=account)
    folder = builder.add_folder("Notes", acct)
    note_id = builder.add_note("Names", folder, acct, body="Names")
    for index, name in enumerate(names):
        builder.add_attachment_with_asset(
            note_id,
            account,
            uti="public.data",
            filename=name,
            identifier=f"NAMED-{index}",
            asset_bytes=f"bytes-{index}".encode(),
        )
    builder.commit()
    builder.close()
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(db))
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    return note_id


@pytest.mark.parametrize("hosted", [False, True])
def test_attachments_export_cleans_hostile_names(tmp_path, monkeypatch, capsys, hosted):
    from notesctl.host_capabilities import CapabilityBundle
    from notesctl.output_capabilities import (
        HOST_ACTIVE_ENV,
        OUTPUT_CAPABILITY_ENV,
        authorize_output_directory,
        finalize_output_receipts,
        output_environment,
        validate_output_metadata,
    )

    note_id = _named_attachments_note(tmp_path, monkeypatch, _HOSTILE_ATTACHMENT_NAMES)
    dest = tmp_path / "out"
    target = str(dest)
    bundle = CapabilityBundle()
    if hosted:
        target, _display = authorize_output_directory(bundle, str(dest))
        validated = validate_output_metadata(bundle.output_metadata, bundle)
        monkeypatch.setenv(OUTPUT_CAPABILITY_ENV, output_environment(validated))
        monkeypatch.setenv(HOST_ACTIVE_ENV, "1")
    try:
        status = main(["--json", "attachments", "--note-id", str(note_id), "--export-dir", target])
    finally:
        finalize_output_receipts(bundle.output_receipts, success=True)
        bundle.close()

    rows = json.loads(capsys.readouterr().out)
    assert status == 0
    assert all(row["exportedTo"] for row in rows)
    names = sorted(path.name for path in dest.iterdir())
    assert len(names) == len(_HOSTILE_ATTACHMENT_NAMES)
    for name in names:
        assert not name.startswith((".", "-"))
        assert not any(character in name for character in "\\‮\x00")
        assert len(os.fsencode(name)) <= 255
    assert "zshenv" in names and "a_b.png" in names


def test_attachments_export_reports_a_failed_item_and_continues(tmp_path, monkeypatch, capsys):
    note_id = _named_attachments_note(tmp_path, monkeypatch, ["one.txt", "two.txt"])
    unreadable = tmp_path / "store" / "Accounts" / "acct-names" / "Media" / "NAMED-0"
    unreadable.chmod(0)
    try:
        status = main(["--json", "attachments", "--note-id", str(note_id), "--export-dir", str(tmp_path / "out")])
    finally:
        unreadable.chmod(0o600)

    rows = {row["identifier"]: row for row in json.loads(capsys.readouterr().out)}
    assert status == 1
    assert rows["NAMED-0"]["exportedTo"] is None and rows["NAMED-0"]["exportError"]
    assert (tmp_path / "out" / "two.txt").read_bytes() == b"bytes-1"


def test_a_paper_import_counts_as_a_write_and_a_paper_read_does_not():
    parser = cli.shared_parser()
    uuid = "11111111-2222-3333-4444-555555555555"
    assert cli._is_real_write(parser.parse_args(["--private", "paper", uuid, "--from-svg", "/tmp/a.svg"]))
    assert cli._is_real_write(parser.parse_args(["--private", "paper", uuid, "--drawing-json", "/tmp/d.json"]))
    assert not cli._is_real_write(parser.parse_args(["paper", "1", "--svg"]))


@pytest.mark.parametrize("thread_seconds", [0, 0.3])
def test_leaving_early_keeps_the_output_the_exit_code_and_running_threads(thread_seconds):
    code = (
        "import sys, threading, time\n"
        "from notesctl import cli\n"
        "def main():\n"
        "    print('answer'); sys.stderr.write('no newline')\n"
        f"    late = lambda: (time.sleep({thread_seconds}), print('thread finished'))\n"
        f"    {thread_seconds} and threading.Thread(target=late).start()\n"
        "    return 3\n"
        "cli.main = main\n"
        "cli.run_and_exit()\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[1], capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (3, "no newline")
    assert done.stdout == ("answer\nthread finished\n" if thread_seconds else "answer\n")


def test_a_hosted_command_starts_without_the_modules_only_the_host_needs():
    # Every command pays for these imports before it can call the Capability Host.
    code = (
        "import sys\n"
        "from notesctl import cli, capability_plan, output_capability_plan\n"
        "cli.parse_command_line(['compose', '--mode', 'append', '--id', 'X', '--blocks', '[]'])\n"
        "print(*sorted(m for m in sys.modules if m.startswith('notesctl.') or m == 'sqlite3'))\n"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).parents[1], capture_output=True, text=True, check=True
    ).stdout.split()
    heavy = {"sqlite3", *(f"notesctl.{name}" for name in (
        "store", "notes_proto", "html_export", "markdown_html", "paper", "svg_import", "paragraph_link_native",
    ))}
    assert "notesctl.read_broker" in loaded and not heavy & set(loaded)
