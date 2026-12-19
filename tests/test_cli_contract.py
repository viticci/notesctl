import argparse
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unicodedata

import pytest

from notesctl import cli
from notesctl.bridge import BridgeError
from notesctl import paper as paper_mod
from notesctl import pencilkit
from notesctl import private as private_mod
from notesctl.store import NotesStoreError


NOTE_UUID = "00000000-0000-0000-0000-000000000001"


def _walk_parsers(parser):
    yield parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _walk_parsers(child)


def _parser_paths(parser, prefix=()):
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, child in action.choices.items():
            if child.prog.split()[-1] != name:
                continue  # an alias (mcp remove) shows the main command's help
            path = (*prefix, name)
            yield path, child
            yield from _parser_paths(child, path)


def _normalized_help(*argv: str) -> str:
    parser = cli.build_parser()
    current = parser
    for name in argv:
        subparsers = next(
            action
            for action in current._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        current = subparsers.choices[name]
    return " ".join(current.format_help().split())


def _display_cell_width(text: str) -> int:
    width = 0
    for character in text:
        category = unicodedata.category(character)
        if unicodedata.combining(character) or category in {"Cf", "Mn", "Me"}:
            continue
        width += 2 if unicodedata.east_asian_width(character) in {"F", "W"} else 1
    return width


def test_help_suppresses_noise_without_losing_meaningful_defaults():
    parser = cli.build_parser()
    for surface in _walk_parsers(parser):
        help_text = surface.format_help()
        assert "(default: None)" not in help_text
        assert "(default: False)" not in help_text

    edit_help = _normalized_help("edit")
    assert edit_help.count("(default: body)") == 1
    assert edit_help.count("(default: 1)") == 1
    assert "--timeout TIMEOUT" in _normalized_help("sync-push")
    assert "(default: 12)" in _normalized_help("sync-push")
    link_help = _normalized_help("link")
    assert "rich adds a preview card (the default)" in link_help
    assert "(default: rich)" not in link_help


def test_top_level_help_names_the_id_types_and_the_write_rules():
    top = _normalized_help()
    assert "notesctl onboard" in top
    assert "notesctl mcp install" in top
    assert "notesctl help COMMAND" in top
    assert "Writes through Notes.app take a Notes Automation ID" in top
    assert "Deep writes take a note UUID" in top
    assert "--dry-run, then the same command with --if-revision <revisionBefore>" in top
    assert "DefaultFolder-CloudKit" in top
    assert "Capability Host, which holds the macOS permissions" in top
    assert cli.COMPATIBILITY_SUMMARY in top


def test_help_explains_setup_permissions_and_lead_visuals():
    attachments = _normalized_help("attachments")
    assert "lead visual" in attachments
    assert "first scan or drawing" in attachments
    assert "exportedKind" in attachments
    assert "thumbnail, not the original" in attachments
    assert "never replaces a file" in attachments

    paragraph = _normalized_help("paragraph-link")
    assert "applenotes:// link and needs no setup" in paragraph
    assert "--resilient returns an HTTPS link" in paragraph
    create = _normalized_help("paragraph-link", "create")
    assert "paragraph ID stored in the note" in create

    assert "holds no Notes permissions" in _normalized_help("url-handler")

    onboard = _normalized_help("onboard")
    for permission in ("Full Disk Access", "Notes Automation", "Speech Recognition"):
        assert permission in onboard
    assert "AI apps need no grants of their own" in onboard

    doctor = _normalized_help("doctor")
    assert f"Capability Host protocol {cli.read_broker_mod.PROTOCOL_VERSION}" in doctor
    assert (
        f"public protocol {cli.bridge_mod.BRIDGE_PROTOCOL_VERSION} with "
        f"{len(cli.bridge_mod.REQUIRED_BRIDGE_ACTIONS)} actions"
    ) in doctor
    private_contract = (
        f"private protocol {private_mod.PRIVATE_PROTOCOL_VERSION} with "
        f"{len(private_mod.REQUIRED_PRIVATE_ACTIONS)} actions"
    )
    assert private_contract in doctor
    assert "cover only the store schema" in doctor
    assert "capabilityHost.ready" in doctor
    assert "capabilityHost.fullReady" in doctor
    assert "features.<name>.available" in doctor
    assert "rerun ./install.sh" in doctor

    assert private_contract in _normalized_help("capabilities")

    permissions = _normalized_help("permissions")
    for target in ("full-disk-access", "automation", "speech-recognition", "status", "restart-host"):
        assert target in permissions
    assert "Run restart-host after you grant or change Full Disk Access" in permissions

    attach = _normalized_help("attach")
    assert "not a symlink" in attach
    assert "8 MiB" in attach


def test_mcp_help_explains_the_server_and_the_write_rules():
    help_text = _normalized_help("mcp")
    assert "same notesctl CLI" in help_text
    assert "signed Capability Host" in help_text
    assert "absolute notesctl launcher" in help_text
    assert "same JSON as notesctl ... --json" in help_text
    assert "revisionBefore" in help_text
    assert "mcp.run-writes" in help_text

    config = _normalized_help("config")
    assert "mcp.run-writes defaults off" in config


def test_help_states_which_macos_each_feature_needs():
    assert "need macOS 27" in cli.COMPATIBILITY_SUMMARY
    for name in ("Section-link chips", "PaperKit vector decoding", "Paper authoring"):
        assert name in cli.COMPATIBILITY_SUMMARY
    assert cli.COMPATIBILITY_SUMMARY in _normalized_help("capabilities")

    paper = _normalized_help("paper")
    assert "On macOS 26 a read returns Notes' raster fallback" in paper
    assert "full vector decoding needs macOS 27" in paper
    assert "Creating a drawing (--from-svg or --drawing-json, not both) needs macOS 27" in paper
    assert "It needs macOS 27" in _normalized_help("link-section")
    assert "Transcribing needs macOS 26 or later" in _normalized_help("transcribe")

    capabilities = _normalized_help("capabilities")
    assert "not with supportedActions" in capabilities
    for feature in (
        "coreDeepWrites",
        "paragraphLinks",
        "paperRasterRead",
        "paperSVGAnalysis",
        "nativeTags",
        "smartFolders",
        "sectionLinkChips",
        "paperVectorDecode",
        "paperAuthoring",
    ):
        assert feature in capabilities


def test_paper_help_documents_svg_analysis_and_authoring_contract():
    assert "Read Paper drawings, analyze an SVG file, or create a Paper drawing" in _normalized_help()
    paper = _normalized_help("paper")

    assert "omit only with --analyze-svg" in paper
    assert "--analyze-svg takes no NOTE_ID and no other option" in paper
    assert "reads no notes and changes nothing" in paper
    assert "--private, and an existing note's UUID" in paper
    for receipt_field in ("importable", "requiredLosses", "analysisDigest"):
        assert receipt_field in paper
    for loss_mode in ("geometry-approximation", "paint-approximation", "drop-content"):
        assert loss_mode in paper
    assert "one --allow-svg-loss per requiredLosses entry" in paper
    assert "importable=false never writes" in paper
    assert "editable strokes, not a pixel-exact copy" in paper
    assert "attach a PNG instead" in paper
    assert "shapes are saved as strokes" in paper


def test_file_options_state_their_limits_and_never_replace_files():
    assert "(UTF-8, up to 1 MiB, not a symlink)" in _normalized_help("compose")
    assert "(UTF-8, up to 1 MiB, not a symlink)" in _normalized_help("edit")
    assert "(UTF-8, up to 1 MiB, not a symlink)" in _normalized_help("import-markdown")
    assert "regular non-symlink UTF-8 files of at most 1 MiB" in _normalized_help("paper")

    exported = _normalized_help("export")
    assert "(UTF-8, up to 256 KiB, not a symlink), or - for stdin" in exported
    assert "where the Capability Host runs the command, --output never replaces a file" in exported
    assert "A failed export can leave new files behind" in exported
    for action in ("validate", "save", "editor"):
        assert "(UTF-8, up to 256 KiB, not a symlink)" in _normalized_help("template", action)

    assert "--export-dir never replaces a file" in _normalized_help("attachments")
    assert "In a normal install, --png never replaces an existing file" in _normalized_help("paper")


def test_commands_reference_explains_how_files_reach_the_capability_host():
    reference = " ".join(
        (Path(__file__).parents[1] / "docs" / "commands.md").read_text(encoding="utf-8").split()
    )
    assert "## Files and the Capability Host" in reference
    assert "open file descriptor" in reference
    assert "never receives the path, the working directory, or the pasteboard" in reference
    assert "`output_exists`" in reference
    assert "overwrite an existing file" in reference
    assert "`broker_output_too_large`" in reference


def test_export_and_import_help_document_the_one_note_boundary():
    exported = _normalized_help("export")
    assert "A folder export is one file, not one file per note" in exported
    assert "import-markdown reads it back as a single note" in exported

    imported = _normalized_help("import-markdown")
    assert "The whole input becomes one note" in imported
    assert "even a folder export with --- separators" in imported


def test_import_help_documents_create_append_and_checklist_semantics():
    imported = _normalized_help("import-markdown")
    assert "always makes a new note" in imported
    assert "titled 'Imported note' by default" in imported
    assert "A first line that is exactly '# <title>' is dropped" in imported
    assert "--append-title (first match, Notes.app only, needs --unguarded)" in imported
    assert "plain rows with ☐ or ☑" in imported
    assert "--private writes native checklists" in imported
    assert "it never matches an existing note" in imported


@pytest.mark.parametrize("command", ["attach", "link"])
def test_title_create_help_never_implies_same_title_matching(command):
    help_text = _normalized_help(command)
    assert "Create a new note with this title; it never matches an existing note" in help_text


def test_html_export_help_documents_the_portable_sidecar_contract():
    exported = _normalized_help("export")
    assert "HTML embeds assets of up to 10 MiB each" in exported
    assert "--no-embed-assets copies them to <output-stem>.assets, or to --assets-dir" in exported
    assert "HTML with --output" in exported


def test_export_help_says_what_to_do_when_a_result_is_too_large():
    exported = _normalized_help("export")
    assert "broker_output_too_large" in exported
    assert "--limit or --note, or write to --output" in exported


def test_every_help_topic_and_top_level_command_stays_documented():
    parser = cli.build_parser()
    topics = list(_parser_paths(parser))
    command_reference = (
        Path(__file__).parents[1] / "docs" / "commands.md"
    ).read_text(encoding="utf-8")
    obsolete_help = (
        "read broker",
        "current terminal/editor",
        "caller still needs Full Disk Access",
        "Top-level NotesCTL still needs Full Disk Access",
    )

    for _path, topic_parser in topics:
        normalized = " ".join(topic_parser.format_help().split()).casefold()
        for obsolete in obsolete_help:
            assert obsolete.casefold() not in normalized

    # Hidden plumbing (cli.HIDDEN_COMMANDS) is internal, not a documented command.
    for command in {path[0] for path, _parser in topics} - cli.HIDDEN_COMMANDS:
        assert (
            f"notesctl {command}" in command_reference
            or f"`{command}`" in command_reference
        ), f"docs/commands.md does not mention the {command!r} command"


@pytest.mark.parametrize("command", ["notes", "recent"])
def test_incremental_notes_help_documents_the_exact_checkpoint(command):
    help_text = _normalized_help(command)
    assert "ISO-8601" in help_text
    assert "a row's modifiedCheckpoint" in help_text
    assert "repeat the same value with a larger limit" in help_text
    assert "Pass start, then the last row's changeCursor" in help_text
    assert "It cannot be combined with --since" in help_text
    assert "not proof that iCloud finished syncing" in help_text


GUARDED_STEPS = "run with --dry-run, then run the same command with --if-revision <revisionBefore>"


@pytest.mark.parametrize(
    "command", ["append", "prepend", "import-markdown", "move", "delete", "compose", "edit"]
)
def test_existing_note_write_help_states_the_two_step_rule(command):
    help_text = _normalized_help(command)
    assert GUARDED_STEPS in help_text
    assert "--unguarded skips that check" in help_text
    for flag in ("--dry-run", "--if-revision IF_REVISION", "--unguarded"):
        assert flag in help_text


def test_edit_help_documents_matching_and_the_attachment_boundary():
    help_text = _normalized_help("edit")
    assert "Takes a note UUID" in help_text
    assert "exact and case-sensitive, and stays inside one paragraph" in help_text
    assert "--expected-count must equal the total number of matches" in help_text
    assert "A guarded edit needs a note without attachments" in help_text
    assert "Generalized in-place editing" in help_text
    assert "Fail if the target is a Quick Note; use it in both steps" in help_text


def test_delete_help_documents_the_private_only_guards():
    help_text = _normalized_help("delete")
    for flag in (
        "--guard-note",
        "--if-guard-revision",
        "--preserve-attachments",
    ):
        assert flag in help_text
    assert "Notes Automation ID, or a note UUID with --private" in help_text
    assert "needs a note without attachments" in help_text
    assert "guardRevisionBefore as --if-guard-revision" in help_text
    assert "does not prove the two notes hold the same content" in help_text


def test_compose_help_documents_the_append_and_attachment_rules():
    help_text = _normalized_help("compose")
    assert "do not add --private" in help_text
    assert "Append and prepend take --id NOTE_UUID" in help_text
    assert "Create takes --title, --folder, and --account. --scope-guard is the only guard it accepts" in help_text
    assert "A guarded target must have no attachments" in help_text
    assert "--preserve-attachments in both steps (text blocks only)" in help_text
    assert "--if-attachment-snapshot-digest" in help_text
    for flag in (
        "--insert-before-heading",
        "--insert-before-occurrence",
        "--insert-before-expected-count",
        "--require-non-system-paper",
    ):
        assert flag in help_text
    assert "fail if the target is a Quick Note; use it in both steps" in help_text


@pytest.mark.parametrize(
    "command",
    [
        "paper",
        "move",
        "delete",
        "import-markdown",
        "attach",
        "compose",
        "edit",
        "pin",
        "unpin",
        "add-tag",
        "remove-tag",
        "checklist",
        "check",
        "uncheck",
        "link",
        "link-section",
        "add-table",
        "highlight",
    ],
)
def test_existing_note_private_mutations_expose_both_scope_guard_forms(command):
    help_text = _normalized_help(command)
    assert "--if-folder-identifier IDENTIFIER" in help_text
    assert "--scope-guard JSON" in help_text


@pytest.mark.parametrize(
    "command",
    ["create", "mkfolder", "rename"],
)
def test_destination_folder_private_mutations_expose_full_scope_guard(command):
    assert "--scope-guard JSON" in _normalized_help(command)


def test_smart_folder_create_exposes_full_scope_guard():
    help_text = _normalized_help("smart-folder", "create")
    assert "--scope-guard JSON" in help_text
    assert "--repair-existing" in help_text
    assert "--if-current-query-json JSON" in help_text


def test_smart_folder_delete_exposes_exact_plan_apply_guards():
    help_text = _normalized_help("smart-folder", "delete")
    for field in (
        "--if-title IF_TITLE",
        "--if-current-query-json JSON",
        "--if-account-identifier IDENTIFIER",
        "--if-parent-identifier IDENTIFIER",
        "--if-root",
        "--dry-run",
        "--if-revision IF_REVISION",
    ):
        assert field in help_text
    assert "Requires --private." in help_text
    assert "smart folders that hold child folders or notes" in help_text
    assert "tombstoneVerified=true" in help_text


def test_rmfolder_exposes_exact_plan_apply_guards():
    help_text = _normalized_help("rmfolder")
    for field in (
        "--if-title IF_TITLE",
        "--if-account-identifier IDENTIFIER",
        "--if-parent-identifier IDENTIFIER",
        "--if-root",
        "--dry-run",
        "--if-revision IF_REVISION",
    ):
        assert field in help_text
    assert "Requires --private." in help_text
    assert "smart folders (use smart-folder delete)" in help_text
    assert "folders that hold notes or subfolders" in help_text
    assert "There is no override" in help_text
    assert "tombstoneVerified=true" in help_text
    assert "--if-root --json" in help_text
    assert "--if-revision <revisionBefore> --json" in help_text


def test_scope_guard_help_names_the_shape_and_the_source_of_folder_identifiers():
    for command in ("pin", "create"):
        help_text = _normalized_help(command)
        assert "notes (identifier, expectedFolderIdentifier)" in help_text
        assert "forbiddenFolderIdentifiers" in help_text
        assert "folder identifiers from folders --json" in help_text
        assert "folder UUID" not in help_text
    pin = _normalized_help("pin")
    assert "Write only if the note is still in this folder" in pin
    assert "not with --scope-guard" in pin
    # A folder identifier is not always a UUID; the top-level help says so once.
    assert "not always UUIDs (for example DefaultFolder-CloudKit)" in _normalized_help()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (("create",), "Folder name (public) or display name/exact identifier (--private)"),
        (("move",), "Target folder name (public) or display name/exact identifier (--private)"),
        (("mkfolder",), "Parent folder display name or exact identifier"),
        (("import-markdown",), "display name/exact identifier (--private) for a new note"),
        (("attach",), "Folder display name or exact identifier for a new note"),
        (("compose",), "Folder display name or exact identifier for a new note"),
        (("link",), "Folder display name or exact identifier for a new note"),
        (("smart-folder", "create"), "Parent folder display name or exact identifier"),
    ],
)
def test_private_folder_destination_help_accepts_exact_identifiers(path, expected):
    assert expected in _normalized_help(*path)


@pytest.mark.parametrize(
    "path",
    [
        ("attach",),
        ("edit",),
        ("check",),
        ("uncheck",),
        ("link",),
        ("link-section",),
        ("smart-folder",),
        ("smart-folder", "create"),
        ("smart-folder", "delete"),
    ],
)
def test_private_only_direct_help_is_self_contained(path):
    assert "Requires --private." in _normalized_help(*path)


def test_cli_forwards_direct_and_full_native_scope_guards(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, **_kwargs: calls.append(payload)
        or private_mod.PrivateResult("updated", {}),
    )
    folder = "00000000-0000-0000-0000-000000000002"
    assert cli.main(
        [
            "--json",
            "--private",
            "pin",
            NOTE_UUID,
            "--if-folder-identifier",
            folder,
        ]
    ) == 0
    capsys.readouterr()
    assert calls.pop() == {
        "action": "set_pinned",
        "identifier": NOTE_UUID,
        "pinned": True,
        "ifFolderIdentifier": folder,
    }

    guard = {
        "notes": [],
        "folders": [folder],
        "forbiddenFolderIdentifiers": [
            "00000000-0000-0000-0000-000000000003"
        ],
    }
    assert cli.main(
        [
            "--json",
            "--private",
            "mkfolder",
            "Child",
            "--parent",
            folder,
            "--scope-guard",
            json.dumps(guard),
        ]
    ) == 0
    capsys.readouterr()
    assert calls.pop() == {
        "action": "create_folder",
        "title": "Child",
        "parent": folder,
        "scopeGuard": guard,
    }


def test_cli_rejects_ambiguous_scope_guard_sources_before_dispatch(
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda *_args, **_kwargs: pytest.fail("ambiguous guard reached helper"),
    )
    folder = "00000000-0000-0000-0000-000000000002"
    assert cli.main(
        [
            "--json",
            "--private",
            "pin",
            NOTE_UUID,
            "--if-folder-identifier",
            folder,
            "--scope-guard",
            json.dumps({"notes": [], "folders": [folder]}),
        ]
    ) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "invalid_request"
    assert "exactly one scope precondition source" in payload["message"]


def test_search_help_documents_boolean_complexity_limits():
    help_text = _normalized_help("search")
    assert "256 tokens" in help_text
    assert "64 levels of parentheses" in help_text
    for syntax in ("title:", "tag:", "has:link|attachment|checklist|drawing", "checklist:done", "words:>250"):
        assert syntax in help_text
    assert "Use TERM or --query, not both" in help_text


@pytest.mark.parametrize("command", ["compose", "import-markdown", "edit", "paper"])
def test_document_command_help_states_the_file_safety_contract(command):
    help_text = _normalized_help(command)
    assert "symlink" in help_text
    assert "UTF-8" in help_text
    assert "1 MiB" in help_text


def test_every_nested_help_surface_parses_and_has_a_description(capsys):
    for path, parser in _parser_paths(cli.build_parser()):
        assert parser.description, " ".join(path)
        with pytest.raises(SystemExit) as exit_info:
            cli.main([*path, "--help"])
        assert exit_info.value.code == 0
        help_text = capsys.readouterr().out
        assert f"usage: notesctl {' '.join(path)}" in help_text


@pytest.mark.parametrize("columns", [80, 100, 120])
def test_all_98_direct_and_json_help_surfaces_fit_terminal_and_match(
    columns,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(
        cli.shutil,
        "get_terminal_size",
        lambda *_args, **_kwargs: os.terminal_size((columns, 24)),
    )
    parser = cli.build_parser()
    surfaces = [((), parser), *_parser_paths(parser)]
    assert len(surfaces) == 98

    for path, surface in surfaces:
        expected = surface.format_help()
        direct_argv = [*path, "--help"] if path else ["--help"]
        with pytest.raises(SystemExit) as exit_info:
            cli.main(direct_argv)
        assert exit_info.value.code == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        assert captured.out == expected

        assert cli.main(["help", *path, "--json"]) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        payload = json.loads(captured.out)
        assert set(payload) == {"status", "topic", "help"}
        assert payload["status"] == "ok"
        assert payload["topic"] == (" ".join(path) if path else None)
        assert payload["help"] == expected

        for rendered in (expected, payload["help"]):
            for line in rendered.splitlines():
                assert _display_cell_width(line) <= columns, surface.prog

    parsers = {path: parser for path, parser in _parser_paths(cli.build_parser())}
    delete_lines = parsers[("delete",)].format_help().splitlines()
    assert max(map(_display_cell_width, delete_lines)) <= columns

    compose_lines = parsers[("compose",)].format_help().splitlines()
    example_commands = [
        line for line in compose_lines if line.lstrip().startswith(("notesctl ", "echo "))
    ]
    assert example_commands
    assert all(line.startswith("  ") for line in example_commands)


def test_every_help_json_topic_is_exact_and_exhaustive(capsys):
    parser = cli.build_parser()
    surfaces = [((), parser), *_parser_paths(parser)]
    assert len(surfaces) == 98

    for path, surface in surfaces:
        assert cli.main(["help", *path, "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert set(payload) == {"status", "topic", "help"}
        assert payload["status"] == "ok"
        assert payload["topic"] == (" ".join(path) if path else None)
        assert payload["help"] == surface.format_help()


def test_plain_help_topic_exactly_matches_direct_help_without_extra_newline(capsys):
    parser = cli.build_parser()
    search_parser = dict(_parser_paths(parser))[("search",)]
    assert cli.run_help_command(parser, ["search"]) == 0
    assert capsys.readouterr().out == search_parser.format_help()


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("create", "which changes the note's metadata"),
        ("setup", "Tailscale Serve route"),
        ("status", "It changes nothing"),
        ("disable", "Saved anchors and notes stay as they are"),
        ("list", "never a note"),
        ("show", "never a note"),
        ("heal", "can change paragraph metadata in the note"),
        ("resolve", "can change paragraph metadata in the note"),
        ("open", "can change paragraph metadata in the note"),
        ("delete", "The note and the resilient-link setup stay as they are"),
    ],
)
def test_paragraph_link_nested_help_states_requirements_and_side_effects(
    action,
    expected,
):
    assert expected in _normalized_help("paragraph-link", action)


def test_sync_push_help_and_result_contract_do_not_claim_upload_completion():
    help_text = _normalized_help("sync-push")
    assert "it quits and relaunches Notes.app" in help_text
    assert "does not verify upload" in help_text
    assert "uploadVerified=false" in help_text


def test_splash_examples_use_only_the_canonical_command(capsys):
    cli.show_splash()
    splash = capsys.readouterr().out
    assert "notesctl recent --limit 5" in splash
    for alias in ("notes", "nctl", "notectl", "applenotes"):
        assert f"\n    {alias} " not in splash


def test_human_capability_output_labels_core_and_lists_each_feature(capsys):
    cli.emit_capabilities(
        {
            "available": False,
            "reason": "context_unavailable",
            "features": {
                "coreDeepWrites": {
                    "available": False,
                    "reason": "context_unavailable",
                },
                "paperSVGAnalysis": {"available": True, "reason": None},
                "paperAuthoring": {
                    "available": False,
                    "reason": "requires_macos_27",
                },
            },
        }
    )

    output = capsys.readouterr().out
    assert "Core deep writes unavailable" in output
    assert "Features:" in output
    assert "coreDeepWrites: unavailable (context_unavailable)" in output
    assert "paperSVGAnalysis: available" in output
    assert "paperAuthoring: unavailable (requires_macos_27)" in output


def test_human_doctor_output_shows_validated_toolchain_and_missing_helper_hint(
    capsys,
):
    cli.emit_doctor(
        {
            "store": {
                "path": "/tmp/NoteStore.sqlite",
                "readable": True,
                "schemaOk": True,
            },
            "notesApp": {"exists": True},
            "helpers": {
                "paperkitDecode": {
                    "installed": False,
                    "build": {"reason": "compile_failed"},
                    "hint": "Rerun ./install.sh and inspect its compiler error.",
                },
                "paperkitCreate": {
                    "installed": True,
                    "build": {"reason": None},
                    "hint": None,
                },
            },
            "helperBuild": {
                "toolchain": {
                    "selection": "alternate",
                    "selected": {
                        "xcodeVersion": "Xcode 27.0",
                        "sdkVersion": "27.0",
                    },
                }
            },
            "privateCapabilities": {"available": True},
        }
    )

    output = capsys.readouterr().out
    assert "Helper paperkitDecode: missing" in output
    assert "Build reason: compile_failed" in output
    assert "Rerun ./install.sh and inspect its compiler error." in output
    assert "PaperKit toolchain: alternate (Xcode 27.0, 27.0)" in output
    assert "Core deep writes: available" in output


def test_human_doctor_output_prints_the_stale_full_disk_access_hint(capsys):
    cli.emit_doctor(
        {
            "store": {
                "path": "/tmp/NoteStore.sqlite",
                "readable": True,
                "schemaOk": True,
            },
            "notesApp": {"exists": True},
            "helpers": {},
            "privateCapabilities": {"available": False},
            "capabilityHost": {
                "permissions": {"fullDiskAccess": "denied"},
                "hint": "run 'notesctl permissions restart-host'",
            },
        }
    )

    output = capsys.readouterr().out
    assert "Capability Host Full Disk Access: denied" in output
    assert "run 'notesctl permissions restart-host'" in output


def test_permissions_restart_host_runs_client_side_and_reports_json(monkeypatch, capsys):
    from notesctl import read_broker

    result = {
        "status": "ok",
        "restarted": True,
        "fullDiskAccess": "authorized",
        "automation": "authorized",
        "speechRecognition": "authorized",
    }
    monkeypatch.setattr(read_broker, "restart_host", lambda: result)

    assert cli.main(["permissions", "restart-host", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == result

    assert cli.main(["permissions", "restart-host"]) == 0
    assert (
        "Capability Host restarted: fullDiskAccess=authorized, automation=authorized, "
        "speechRecognition=authorized"
    ) in capsys.readouterr().out


def test_permissions_restart_host_exits_nonzero_on_error(monkeypatch, capsys):
    from notesctl import read_broker

    result = {
        "status": "error",
        "restarted": False,
        "error": "launchctl kickstart failed: Could not find service",
    }
    monkeypatch.setattr(read_broker, "restart_host", lambda: result)

    assert cli.main(["permissions", "restart-host", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == result

    assert cli.main(["permissions", "restart-host"]) == 1
    assert "Capability Host restart failed: launchctl kickstart failed" in capsys.readouterr().out


def test_recent_is_a_real_notes_alias_for_include_deleted(basic_store, capsys):
    assert cli.main(["--json", "recent", "--include-deleted"]) == 0
    titles = {note["title"] for note in json.loads(capsys.readouterr().out)}
    assert "Recently Deleted Item" in titles
    assert "Deleted Draft" in titles


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "notes", "--limit", "not-an-integer"],
        ["notes", "--limit", "-1", "--json"],
    ],
)
def test_json_parser_errors_use_the_structured_error_contract(argv, capsys):
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == "usage_error"
    assert payload["message"]
    assert captured.err == ""


def test_json_unknown_commands_have_suggestions(capsys):
    assert cli.main(["--format", "json", "serch"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "status": "error",
        "code": "unknown_command",
        "message": "unknown command 'serch'",
        "suggestions": ["search"],
    }
    assert captured.err == ""


def test_json_mode_without_a_command_returns_a_structured_error(capsys):
    assert cli.main(["--json"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "status": "error",
        "code": "command_required",
        "message": "a command is required; run 'notesctl help'",
    }
    assert captured.err == ""


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (NotesStoreError("store failed"), "notes_store_error"),
        (BridgeError("bridge failed"), "bridge_error"),
        (ValueError("request failed"), "invalid_request"),
        (OSError("filesystem failed"), "os_error"),
    ],
)
def test_runtime_json_errors_use_the_stable_error_envelope(
    error,
    code,
    monkeypatch,
    capsys,
):
    def fail(_args):
        raise error

    monkeypatch.setattr(cli, "run_command", fail)

    assert cli.main(["--json", "stats"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "error",
        "code": code,
        "message": str(error),
    }


def test_help_command_honors_json_output(capsys):
    assert cli.main(["help", "search", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["topic"] == "search"
    assert "usage: notesctl search" in payload["help"]


def test_top_level_help_json_contract_stays_stable(capsys):
    assert cli.main(["help", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["status"] == "ok"
    assert payload["topic"] is None
    assert "usage: notesctl" in payload["help"]


@pytest.mark.parametrize(
    ("topic_path", "usage"),
    [
        (("template", "list"), "usage: notesctl template list"),
        (("paragraph-link", "create"), "usage: notesctl paragraph-link create"),
        (("paragraph-link", "resolve"), "usage: notesctl paragraph-link resolve"),
    ],
)
def test_help_command_resolves_nested_topics_as_json(topic_path, usage, capsys):
    assert cli.main(["help", *topic_path, "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert captured.err == ""
    assert payload["status"] == "ok"
    assert payload["topic"] == " ".join(topic_path)
    assert usage in payload["help"]


def test_nested_help_command_suggests_actions_with_json_errors(capsys):
    assert cli.main(["help", "template", "lisst", "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert captured.err == ""
    assert payload == {
        "status": "error",
        "code": "unknown_command",
        "message": "unknown command 'lisst' under 'template'",
        "suggestions": ["list"],
    }


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["--json", "export", "--output", "/tmp/ignored.json"],
            "export --output requires --export-format markdown or html",
        ),
        (
            ["--json", "export", "--no-embed-assets"],
            "export --no-embed-assets requires --export-format html",
        ),
        (
            [
                "--json",
                "export",
                "--export-format",
                "markdown",
                "--no-embed-assets",
            ],
            "export --no-embed-assets requires --export-format html",
        ),
        (
            [
                "--json",
                "export",
                "--export-format",
                "html",
                "--no-embed-assets",
            ],
            "export --no-embed-assets requires --output",
        ),
        (
            [
                "--json",
                "export",
                "--export-format",
                "html",
                "--output",
                "/tmp/ignored.html",
                "--assets-dir",
                "/tmp/ignored.assets",
            ],
            "export --assets-dir requires templated Markdown or non-embedded HTML",
        ),
        (
            [
                "--json",
                "export",
                "--export-format",
                "markdown",
                "--assets-dir",
                "/tmp/ignored.assets",
            ],
            "export --assets-dir requires templated Markdown or non-embedded HTML",
        ),
    ],
)
def test_export_rejects_options_that_do_not_apply_before_store_open(
    argv,
    message,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(
        cli,
        "NotesStore",
        lambda *_args, **_kwargs: pytest.fail("invalid export opened the Notes store"),
    )

    assert cli.main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert message in payload["message"]


class _ReadStore:
    def __init__(self, note):
        self.note = note
        self.mergeable_reads = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get_note(self, _note_id):
        return self.note

    def attachment_mergeable_data(self, attachment_id):
        self.mergeable_reads.append(attachment_id)
        return b"drawing-data"


def _html_marker(identifier: str, uti: str) -> dict:
    return {
        "style": "body",
        "text": "\ufffc",
        "runs": [
            {
                "text": "[attachment]",
                "attachmentMarker": True,
                "attachmentIdentifier": identifier,
                "attachmentUti": uti,
            }
        ],
    }


def test_direct_nonembedded_html_export_copies_portable_sidecar_assets(
    tmp_path,
    monkeypatch,
    capsys,
):
    from notesctl import html_export as html_export_mod

    notes_root = tmp_path / "Library" / "Group Containers" / "Notes"
    notes_root.mkdir(parents=True)
    photo = notes_root / "photo one.png"
    preview = notes_root / "Card Preview.png"
    photo.write_bytes(b"photo")
    preview.write_bytes(b"preview")
    note = {
        "id": 42,
        "title": "Portable",
        "blocks": [
            _html_marker("PHOTO", "public.png"),
            _html_marker("DRAWING", "com.apple.drawing.2"),
            _html_marker("CARD", "public.url"),
        ],
        "attachments": [
            {
                "id": 1,
                "identifier": "PHOTO",
                "kind": "image",
                "uti": "public.png",
                "filename": photo.name,
                "assetPaths": [str(photo)],
                "paths": [str(photo)],
            },
            {
                "id": 2,
                "identifier": "DRAWING",
                "kind": "drawing",
                "uti": "com.apple.drawing.2",
                "filename": "Sketch",
                "assetPaths": [],
                "paths": [],
            },
            {
                "id": 3,
                "identifier": "CARD",
                "kind": "url",
                "uti": "public.url",
                "title": "Card",
                "url": "https://example.com/card",
                "assetPaths": [],
                "paths": [str(preview)],
                "previewPath": str(preview),
            },
        ],
    }
    monkeypatch.setattr(pencilkit, "decode_blob", lambda _blob: {})
    monkeypatch.setattr(
        html_export_mod,
        "drawing_to_svg",
        lambda _drawing: '<svg xmlns="http://www.w3.org/2000/svg"><path/></svg>',
    )
    destination = tmp_path / "my export.html"
    args = cli.build_parser().parse_args(
        [
            "--json",
            "export",
            "--note",
            "42",
            "--export-format",
            "html",
            "--no-embed-assets",
            "--output",
            str(destination),
        ]
    )
    cli._prepare_export_template(args)

    assert cli.run_export(_ReadStore(note), args) == 0
    receipt = json.loads(capsys.readouterr().out)
    rendered = destination.read_text()

    assert receipt == {"format": "html", "count": 1, "output": str(destination)}
    assert 'src="my%20export.assets/photo%20one.png"' in rendered
    assert 'src="my%20export.assets/Sketch.svg"' in rendered
    assert 'src="my%20export.assets/Card%20Preview.png"' in rendered
    assert (tmp_path / "my export.assets" / "photo one.png").read_bytes() == b"photo"
    assert (tmp_path / "my export.assets" / "Sketch.svg").read_text().startswith("<svg")
    assert (tmp_path / "my export.assets" / "Card Preview.png").read_bytes() == b"preview"
    assert str(notes_root) not in rendered
    assert "file:" not in rendered
    assert "notesctl-output-capability:" not in rendered


def test_direct_nonembedded_html_output_failure_leaves_inspectable_sidecar(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "photo.png"
    source.write_bytes(b"photo")
    note = {
        "id": 42,
        "title": "Failure",
        "blocks": [_html_marker("PHOTO", "public.png")],
        "attachments": [
            {
                "id": 1,
                "identifier": "PHOTO",
                "kind": "image",
                "uti": "public.png",
                "filename": source.name,
                "assetPaths": [str(source)],
                "paths": [str(source)],
            }
        ],
    }
    destination = tmp_path / "failed.html"
    args = cli.build_parser().parse_args(
        [
            "export",
            "--note",
            "42",
            "--export-format",
            "html",
            "--no-embed-assets",
            "--output",
            str(destination),
        ]
    )
    cli._prepare_export_template(args)
    monkeypatch.setattr(
        cli,
        "write_output_text",
        lambda *_args: (_ for _ in ()).throw(OSError("output failed")),
    )

    with pytest.raises(OSError, match="output failed"):
        cli.run_export(_ReadStore(note), args)

    assert not destination.exists()
    sidecar = tmp_path / "failed.assets"
    assert sidecar.is_dir()
    assert (sidecar / "photo.png").read_bytes() == b"photo"


def test_direct_nonembedded_html_supports_an_explicit_sibling_sidecar(
    tmp_path,
    capsys,
):
    source = tmp_path / "photo.png"
    source.write_bytes(b"photo")
    published = tmp_path / "published"
    published.mkdir()
    destination = published / "note.html"
    assets = tmp_path / "assets (QA)"
    note = {
        "id": 42,
        "title": "Explicit",
        "blocks": [_html_marker("PHOTO", "public.png")],
        "attachments": [
            {
                "id": 1,
                "identifier": "PHOTO",
                "kind": "image",
                "uti": "public.png",
                "filename": source.name,
                "assetPaths": [str(source)],
                "paths": [str(source)],
            }
        ],
    }
    args = cli.build_parser().parse_args(
        [
            "--json",
            "export",
            "--note",
            "42",
            "--export-format",
            "html",
            "--no-embed-assets",
            "--output",
            str(destination),
            "--assets-dir",
            str(assets),
        ]
    )
    cli._prepare_export_template(args)

    assert cli.run_export(_ReadStore(note), args) == 0
    capsys.readouterr()

    rendered = destination.read_text()
    assert 'src="../assets%20%28QA%29/photo.png"' in rendered
    assert (assets / "photo.png").read_bytes() == b"photo"
    assert str(source) not in rendered


def test_open_launch_failure_is_structured_and_nonzero(monkeypatch, capsys):
    store = _ReadStore(
        {"id": 42, "identifier": "NOTE", "deepLink": "applenotes://showNote?identifier=NOTE"}
    )
    monkeypatch.setattr(cli, "NotesStore", lambda: store)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="LaunchServices rejected the URL",
        ),
    )

    assert cli.main(["--json", "open", "42", "--launch"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert "LaunchServices rejected the URL" in payload["message"]


def test_drawing_ignores_paperkit_and_nonclassic_drawing_rows(
    monkeypatch,
    capsys,
):
    store = _ReadStore(
        {
            "id": 42,
            "identifier": "NOTE",
            "attachments": [
                {"id": 1, "identifier": "PAPER", "kind": "drawing", "uti": "com.apple.paper"},
                {"id": 2, "identifier": "CLASSIC", "kind": "drawing", "uti": "com.apple.drawing.2"},
                {"id": 3, "identifier": "OTHER", "kind": "drawing", "uti": "public.data"},
            ],
        }
    )
    monkeypatch.setattr(cli, "NotesStore", lambda: store)
    monkeypatch.setattr(pencilkit, "decode_blob", lambda _blob: {"strokes": []})

    assert cli.main(["--json", "drawing", "42"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert store.mergeable_reads == [2]
    assert [item["attachmentIdentifier"] for item in payload["drawings"]] == ["CLASSIC"]


def test_paper_png_uses_the_best_decoded_export(monkeypatch, tmp_path, capsys):
    store = _ReadStore({"id": 42, "identifier": "NOTE", "attachments": []})
    drawing = {"pngBase64": "decoded", "fallbackImagePath": "/tmp/fallback.png"}
    destination = tmp_path / "paper.png"
    seen = []
    monkeypatch.setattr(cli, "NotesStore", lambda: store)
    monkeypatch.setattr(
        paper_mod,
        "decode_note_papers",
        lambda _store, _note_id: {"noteId": 42, "drawings": [drawing]},
    )
    monkeypatch.setattr(
        paper_mod,
        "export_decoded_png",
        lambda value, path: seen.append((value, path)) or Path(path),
    )

    assert cli.main(["--json", "paper", "42", "--png", str(destination)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert seen == [(drawing, str(destination))]
    assert payload["png"] == str(destination)


def test_paper_decode_error_is_structured_in_json(monkeypatch, capsys):
    store = _ReadStore({"id": 42, "identifier": "NOTE", "attachments": []})
    monkeypatch.setattr(cli, "NotesStore", lambda: store)
    monkeypatch.setattr(cli.read_broker_mod, "force_requested", lambda: False)
    monkeypatch.setattr(cli.read_broker_mod, "routing_available", lambda: False)
    monkeypatch.setattr(
        paper_mod,
        "decode_note_papers",
        lambda _store, _note_id: (_ for _ in ()).throw(
            paper_mod.PaperError("paper bundle exceeds its reference limit")
        ),
    )

    assert cli.main(["--json", "paper", "42"]) == 1

    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "status": "error",
        "code": "paper_error",
        "message": "paper bundle exceeds its reference limit",
    }


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["--json", "--private", "highlight", NOTE_UUID, "Mint", "--match", ""],
            "highlight --match cannot be empty",
        ),
        (
            ["--json", "--private", "highlight", NOTE_UUID, "Mint", "--match", "   "],
            "highlight --match cannot be empty",
        ),
        (
            [
                "--json",
                "--private",
                "edit",
                NOTE_UUID,
                "--insert-after",
                "Anchor",
                "--blocks",
                "[]",
                "--blocks-file",
                "/tmp/blocks.json",
            ],
            "edit accepts --blocks or --blocks-file, not both",
        ),
        (
            [
                "--json",
                "--private",
                "link",
                "https://example.com",
                "--id",
                NOTE_UUID,
                "--mode",
                "raw",
                "--text",
                "ignored",
            ],
            "link --text is only valid with --mode hyperlink",
        ),
        (
            [
                "--json",
                "--private",
                "link",
                "https://example.com",
                "--id",
                NOTE_UUID,
                "--text",
                "ignored",
            ],
            "link --text is only valid with --mode hyperlink",
        ),
        (
            [
                "--json",
                "--private",
                "smart-folder",
                "create",
                "Bad",
                "--query-json",
                "[]",
            ],
            "smart-folder --query-json must be a JSON object",
        ),
        (
            [
                "--json",
                "--private",
                "smart-folder",
                "create",
                "Bad",
                "--query-json",
                "not-json",
            ],
            "smart-folder --query-json is not valid JSON",
        ),
    ],
)
def test_new_write_validation_is_structured_and_side_effect_free(
    argv,
    message,
    monkeypatch,
    capsys,
):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("invalid input reached the private helper")

    monkeypatch.setattr(private_mod, "require_private", forbidden)
    monkeypatch.setattr(private_mod, "private_call_result", forbidden)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(""))

    assert cli.main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert message in payload["message"]


def test_blocks_file_json_error_names_the_file_option(
    monkeypatch,
    tmp_path,
    capsys,
):
    blocks_file = tmp_path / "blocks.json"
    blocks_file.write_text("{", encoding="utf-8")
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda *_args, **_kwargs: pytest.fail("invalid blocks reached the helper"),
    )

    assert cli.main(
        [
            "--json",
            "--private",
            "edit",
            NOTE_UUID,
            "--insert-after",
            "Anchor",
            "--blocks-file",
            str(blocks_file),
        ]
    ) == 1
    message = json.loads(capsys.readouterr().out)["message"]
    assert message.startswith("--blocks-file is not valid JSON")
    assert "--blocks is not valid JSON" not in message


def _document_file_argv(command: str, path: Path) -> list[str]:
    if command == "compose":
        return ["--json", "compose", "--file", str(path)]
    return [
        "--json",
        "import-markdown",
        "--file",
        str(path),
        "--title",
        "Imported",
    ]


def _document_stdin_argv(command: str) -> list[str]:
    if command == "compose":
        return ["--json", "compose"]
    return ["--json", "import-markdown", "--title", "Imported"]


def _forbid_document_dispatch(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        pytest.fail("invalid document input reached a Notes write surface")

    monkeypatch.setattr(private_mod, "require_private", forbidden)
    monkeypatch.setattr(private_mod, "private_call_result", forbidden)
    monkeypatch.setattr(cli.bridge_mod, "create_note_html", forbidden)
    monkeypatch.setattr(cli.bridge_mod, "append_html", forbidden)


@pytest.mark.parametrize("command", ["compose", "import-markdown"])
def test_document_file_inputs_enforce_the_shared_byte_limit(
    command,
    monkeypatch,
    tmp_path,
    capsys,
):
    monkeypatch.setattr(private_mod, "MAX_INPUT_BYTES", 32)
    _forbid_document_dispatch(monkeypatch)
    source = tmp_path / "oversized-input"
    source.write_bytes(b"x" * 33)

    assert cli.main(_document_file_argv(command, source)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert "exceeds the 32-byte input limit" in payload["message"]


def test_compose_does_not_treat_an_explicit_empty_file_as_piped_input(
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(
        cli.sys,
        "stdin",
        io.StringIO('{"title":"Wrong source","blocks":["body"]}'),
    )
    _forbid_document_dispatch(monkeypatch)

    assert cli.main(["--json", "compose", "--file", ""]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert payload["message"] == "compose --file input path must be non-empty"


@pytest.mark.parametrize("command", ["compose", "import-markdown"])
def test_document_stdin_inputs_enforce_the_shared_utf8_byte_limit(
    command,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(private_mod, "MAX_INPUT_BYTES", 32)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("é" * 17))
    _forbid_document_dispatch(monkeypatch)

    assert cli.main(_document_stdin_argv(command)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert "exceeds the 32-byte input limit" in payload["message"]


@pytest.mark.parametrize("command", ["compose", "import-markdown"])
def test_document_file_inputs_reject_symlinks_before_dispatch(
    command,
    monkeypatch,
    tmp_path,
    capsys,
):
    _forbid_document_dispatch(monkeypatch)
    target = tmp_path / "target"
    target.write_text("[]", encoding="utf-8")
    source = tmp_path / "linked-input"
    source.symlink_to(target)

    assert cli.main(_document_file_argv(command, source)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert "regular non-symlink file" in payload["message"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO creation requires POSIX")
@pytest.mark.parametrize("command", ["compose", "import-markdown"])
def test_document_file_inputs_reject_fifos_without_blocking(
    command,
    monkeypatch,
    tmp_path,
    capsys,
):
    _forbid_document_dispatch(monkeypatch)
    source = tmp_path / "input.fifo"
    os.mkfifo(source)

    assert cli.main(_document_file_argv(command, source)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert "regular non-symlink file" in payload["message"]


def test_raw_link_payload_omits_the_hyperlink_text_field(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload) or private_mod.PrivateResult("updated", {}),
    )

    assert cli.main(
        [
            "--json",
            "--private",
            "link",
            "https://example.com",
            "--id",
            NOTE_UUID,
            "--mode",
            "raw",
        ]
    ) == 0
    capsys.readouterr()
    assert "text" not in calls[0]


@pytest.mark.parametrize("timeout", ["0", "121", "not-a-number"])
def test_sync_push_timeout_is_bounded_and_structured(timeout, capsys):
    assert cli.main(["--json", "sync-push", "--timeout", timeout]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "usage_error"
    assert "--timeout" in payload["message"]


def test_sync_push_open_failure_is_structured_and_nonzero(monkeypatch, capsys):
    def fake_run(argv, **_kwargs):
        if argv[0] == "/usr/bin/pgrep":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        assert argv[0] == "/usr/bin/open"
        return SimpleNamespace(returncode=1, stdout="", stderr="launch failed")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.main(["--json", "sync-push"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert "could not launch Notes.app: launch failed" in payload["message"]


def test_sync_push_quit_timeout_is_structured_and_nonzero(monkeypatch, capsys):
    def fake_run(argv, **_kwargs):
        if argv[0] == "/usr/bin/pgrep":
            return SimpleNamespace(returncode=0, stdout="123", stderr="")
        raise cli.subprocess.TimeoutExpired(argv, 12)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.main(["--json", "sync-push"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert "while asking Notes.app to quit" in payload["message"]


def test_sync_push_requires_notes_to_be_running_after_open(monkeypatch, capsys):
    def fake_run(argv, **_kwargs):
        return SimpleNamespace(
            returncode=0 if argv[0] == "/usr/bin/open" else 1,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: None)

    assert cli.main(["--json", "sync-push", "--timeout", "1"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert "pending changes were not scheduled" in payload["message"]


class _TranscribeStore:
    def __init__(self, attachments):
        self.attachments = attachments

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get_note(self, _note_id):
        return {"id": 42, "attachments": self.attachments}


def _configure_transcribe(monkeypatch, tmp_path, attachments, run):
    helper = tmp_path / "notesctl-transcribe"
    helper.write_text("helper", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setattr(cli, "NotesStore", lambda: _TranscribeStore(attachments))
    monkeypatch.setattr(cli, "resolve_binary_path", lambda *_args: helper)
    monkeypatch.setattr(cli.subprocess, "run", run)


def test_offline_transcribe_rejects_a_nonexecutable_helper_before_launch(
    monkeypatch,
    tmp_path,
    capsys,
):
    helper = tmp_path / "notesctl-transcribe"
    helper.write_text("helper", encoding="utf-8")
    helper.chmod(0o644)
    monkeypatch.setattr(
        cli,
        "NotesStore",
        lambda: _TranscribeStore(
            [{"kind": "audio", "identifier": "AUDIO-1", "paths": ["/tmp/a.m4a"]}]
        ),
    )
    monkeypatch.setattr(cli, "resolve_binary_path", lambda *_args: helper)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("nonexecutable helper was launched"),
    )

    assert cli.main(["--json", "transcribe", "42"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert "not installed or executable" in payload["message"]


def test_offline_transcribe_full_success_has_a_success_envelope(
    monkeypatch,
    tmp_path,
    capsys,
):
    _configure_transcribe(
        monkeypatch,
        tmp_path,
        [{"kind": "audio", "identifier": "AUDIO-1", "paths": ["/tmp/a.m4a"]}],
        lambda argv, **_kwargs: cli.subprocess.CompletedProcess(
            argv,
            0,
            stdout='{"status":"ok","locale":"en-US","transcript":"Hello"}',
            stderr="",
        ),
    )

    assert cli.main(["--json", "transcribe", "42"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["transcripts"][0]["transcript"] == "Hello"


def test_offline_transcribe_reports_partial_success_and_exits_nonzero(
    monkeypatch,
    tmp_path,
    capsys,
):
    responses = iter(
        [
            (0, '{"status":"ok","locale":"en-US","transcript":"First"}', ""),
            (1, '{"status":"error","code":"unsupported_audio","message":"bad audio"}', ""),
        ]
    )

    def fake_run(argv, **_kwargs):
        return_code, stdout, stderr = next(responses)
        return cli.subprocess.CompletedProcess(
            argv,
            return_code,
            stdout=stdout,
            stderr=stderr,
        )

    _configure_transcribe(
        monkeypatch,
        tmp_path,
        [
            {"kind": "audio", "identifier": "AUDIO-1", "paths": ["/tmp/a.m4a"]},
            {"kind": "audio", "identifier": "AUDIO-2", "paths": ["/tmp/b.m4a"]},
        ],
        fake_run,
    )

    assert cli.main(["--json", "transcribe", "42"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "partial"
    assert [item["status"] for item in payload["transcripts"]] == ["ok", "error"]
    assert payload["transcripts"][1]["code"] == "unsupported_audio"
    assert payload["transcripts"][1]["returnCode"] == 1


@pytest.mark.parametrize(
    ("return_code", "stdout", "stderr", "expected_code"),
    [
        (0, "", "", "invalid_helper_response"),
        (0, "[]", "", "invalid_helper_response"),
        (0, '{"status":"ok"}', "", "invalid_helper_response"),
        (
            7,
            '{"status":"ok","transcript":"not trustworthy"}',
            "",
            "invalid_helper_response",
        ),
        (
            1,
            '{"status":"error","code":"unsupported_audio","message":"bad audio"}',
            "",
            "unsupported_audio",
        ),
    ],
)
def test_offline_transcribe_validates_helper_exit_and_json_contract(
    return_code,
    stdout,
    stderr,
    expected_code,
    monkeypatch,
    tmp_path,
    capsys,
):
    _configure_transcribe(
        monkeypatch,
        tmp_path,
        [{"kind": "audio", "identifier": "AUDIO-1", "paths": ["/tmp/a.m4a"]}],
        lambda argv, **_kwargs: cli.subprocess.CompletedProcess(
            argv,
            return_code,
            stdout=stdout,
            stderr=stderr,
        ),
    )

    assert cli.main(["--json", "transcribe", "42"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["transcripts"][0]["code"] == expected_code


def test_offline_transcribe_timeout_is_an_attachment_error(
    monkeypatch,
    tmp_path,
    capsys,
):
    def timeout(argv, **_kwargs):
        raise cli.subprocess.TimeoutExpired(argv, 600)

    _configure_transcribe(
        monkeypatch,
        tmp_path,
        [{"kind": "audio", "identifier": "AUDIO-1", "paths": ["/tmp/a.m4a"]}],
        timeout,
    )

    assert cli.main(["--json", "transcribe", "42"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["transcripts"][0]["code"] == "transcription_timeout"
