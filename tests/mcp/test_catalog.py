"""Tool catalog: frozen surface, descriptors, argv grammar, argument validation, widget actions."""

from __future__ import annotations

import json

import pytest

from notesctl.mcp.catalog import TOOLS, TOOLS_BY_NAME
from notesctl.mcp.jsonrpc import INVALID_PARAMS, JsonRpcError
from notesctl.mcp.schema import TOOL_OUTPUT_SCHEMA, validate_arguments
from notesctl.mcp.ui_actions import actions_for_tool
from tests.mcp.contract import MCP_TOOL_NAMES

UUID = "0A1B2C3D-0000-4000-8000-000000000042"
FOLDER = "Folder-Notes"
BLOCKS = [{"type": "body", "text": "x"}]
OPERATIONS = [{"op": "replace", "selector": {"kind": "text", "text": "a"}, "text": "b"}]
XCOREDATA = "x-coredata://0BB0C1D2-3E4F-4A5B-8C6D-7E8F9A0B1C2D/ICNote/p42"


def test_catalog_matches_the_frozen_tool_surface() -> None:
    names = [tool.name for tool in TOOLS]
    assert names == list(MCP_TOOL_NAMES)
    assert len(set(names)) == len(names)
    assert TOOLS_BY_NAME["notesctl_search"].read_only and TOOLS_BY_NAME["notesctl_preview_edit"].read_only
    assert TOOLS_BY_NAME["notesctl_trash"].destructive and TOOLS_BY_NAME["notesctl_run"].destructive
    assert not TOOLS_BY_NAME["notesctl_create"].read_only and not TOOLS_BY_NAME["notesctl_create"].destructive


def test_every_descriptor_carries_schemas_and_annotations() -> None:
    for tool in TOOLS:
        entry = tool.descriptor()
        assert entry["name"] == tool.name and entry["title"] and entry["description"]
        assert entry["inputSchema"]["type"] == "object"
        assert entry["inputSchema"]["additionalProperties"] is False
        assert "$schema" not in entry["inputSchema"]
        assert entry["outputSchema"] is TOOL_OUTPUT_SCHEMA
        annotations = entry["annotations"]
        assert annotations["readOnlyHint"] is tool.read_only
        assert annotations["destructiveHint"] is tool.destructive
        assert annotations["openWorldHint"] is False
        assert isinstance(annotations["idempotentHint"], bool)
        assert "_meta" not in entry


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("notesctl_search", {"query": "milk", "limit": 5, "folder": "Work"}, ["search", "--limit=5", "--folder=Work", "--query=milk"]),
        ("notesctl_search", {"query": "milk", "account": "iCloud"}, ["search", '--query=account:"iCloud" AND (milk)']),
        ("notesctl_recent", {"limit": 3, "since": "2026-01-01"}, ["recent", "--limit=3", "--since=2026-01-01"]),
        ("notesctl_recent", {"limit": 3, "changed_after": "start"}, ["recent", "--limit=3", "--changed-after=start"]),
        ("notesctl_show", {"note_id": "42"}, ["show", "42"]),
        ("notesctl_attachments", {"note_id": 7, "first_image": True}, ["attachments", "--note-id", "7", "--first-image"]),
        ("notesctl_attachments", {"note_id": UUID}, ["attachments", "--note-id", UUID]),
        ("notesctl_links", {"include_inline": True}, ["links", "--include-inline"]),
        ("notesctl_transcribe", {"note_id": "9"}, ["transcribe", "9", "--stored"]),
        ("notesctl_open_link", {"note_id": "9"}, ["open", "9"]),
        ("notesctl_sync_status", {"note_id": "9"}, ["sync-status", "--note=9"]),
        ("notesctl_sync_status", {"receipt": "R", "wait": 20}, ["sync-status", "--receipt=R", "--wait=20"]),
        (
            "notesctl_create",
            {"title": "T", "blocks": BLOCKS, "folder": "Notes"},
            ["compose", "--mode", "create", "--title=T", "--folder=Notes", "--blocks", json.dumps(BLOCKS, separators=(",", ":"))],
        ),
        (
            "notesctl_preview_add_content",
            {"note_uuid": UUID, "folder_identifier": FOLDER, "position": "append", "blocks": BLOCKS},
            ["compose", "--mode", "append", "--id", UUID, "--blocks", json.dumps(BLOCKS, separators=(",", ":")), "--if-folder-identifier", FOLDER, "--require-non-system-paper", "--dry-run"],
        ),
        (
            "notesctl_add_content",
            {"note_uuid": UUID, "folder_identifier": FOLDER, "position": "prepend", "blocks": BLOCKS, "revision_before": "R"},
            ["compose", "--mode", "prepend", "--id", UUID, "--blocks", json.dumps(BLOCKS, separators=(",", ":")), "--if-folder-identifier", FOLDER, "--require-non-system-paper", "--if-revision", "R"],
        ),
        (
            "notesctl_preview_add_content",
            {"note_uuid": UUID, "folder_identifier": FOLDER, "position": "append", "blocks": BLOCKS, "preserve_attachments": True},
            ["compose", "--mode", "append", "--id", UUID, "--blocks", json.dumps(BLOCKS, separators=(",", ":")), "--if-folder-identifier", FOLDER, "--require-non-system-paper", "--preserve-attachments", "--dry-run"],
        ),
        (
            "notesctl_add_content",
            {"note_uuid": UUID, "folder_identifier": FOLDER, "position": "append", "blocks": BLOCKS, "revision_before": "attachments-v1:R|D"},
            ["compose", "--mode", "append", "--id", UUID, "--blocks", json.dumps(BLOCKS, separators=(",", ":")), "--if-folder-identifier", FOLDER, "--require-non-system-paper", "--preserve-attachments", "--if-revision", "R", "--if-attachment-snapshot-digest", "D"],
        ),
        (
            "notesctl_preview_batch",
            {"operation": "trash", "notes": [{"identifier": UUID, "folderIdentifier": FOLDER}]},
            ["--private", "batch", "delete", "--items", json.dumps([{"identifier": UUID, "ifFolderIdentifier": FOLDER}], separators=(",", ":")), "--dry-run"],
        ),
        (
            "notesctl_apply_batch",
            {"operation": "move", "folder": "Folder-Work", "items": [{"identifier": UUID, "ifRevision": "R", "ifFolderIdentifier": FOLDER}]},
            ["--private", "batch", "move", "--items", json.dumps([{"identifier": UUID, "ifRevision": "R", "ifFolderIdentifier": FOLDER}], separators=(",", ":")), "--folder", "Folder-Work"],
        ),
        ("notesctl_import_markdown", {"markdown": "# x", "title": "T", "private": True}, ["--private", "import-markdown", "--text=# x", "--title=T"]),
        ("notesctl_import_markdown", {"markdown": "a\nb", "title": "T", "line_breaks": "soft"}, ["import-markdown", "--text=a\nb", "--title=T", "--line-breaks=soft"]),
        ("notesctl_move", {"note_id": XCOREDATA, "folder": "Work"}, ["move", XCOREDATA, "--folder=Work"]),
        ("notesctl_move", {"note_id": XCOREDATA, "folder": "Work", "dry_run": True}, ["move", XCOREDATA, "--folder=Work", "--dry-run"]),
        (
            "notesctl_move",
            {"note_id": XCOREDATA, "folder": "Work", "revision_before": "R"},
            ["move", XCOREDATA, "--folder=Work", "--if-revision=R"],
        ),
        (
            "notesctl_move",
            {"note_id": UUID, "folder": "Work", "folder_identifier": FOLDER, "dry_run": True},
            ["--private", "move", UUID, "--folder=Work", f"--if-folder-identifier={FOLDER}", "--dry-run"],
        ),
        ("notesctl_mkfolder", {"name": "Sub", "parent": "P"}, ["--private", "mkfolder", "--parent=P", "--", "Sub"]),
        (
            "notesctl_preview_edit",
            {"note_uuid": UUID, "folder_identifier": FOLDER, "operations": OPERATIONS},
            ["--private", "edit", UUID, "--operations", json.dumps(OPERATIONS, separators=(",", ":")), "--if-folder-identifier", FOLDER, "--require-non-system-paper", "--dry-run"],
        ),
        (
            "notesctl_apply_edit",
            {"note_uuid": UUID, "folder_identifier": FOLDER, "operations": OPERATIONS, "revision_before": "R"},
            ["--private", "edit", UUID, "--operations", json.dumps(OPERATIONS, separators=(",", ":")), "--if-folder-identifier", FOLDER, "--require-non-system-paper", "--if-revision", "R"],
        ),
        ("notesctl_add_tags", {"note_uuid": UUID, "folder_identifier": FOLDER, "tags": ["a", "#b", "-c"]}, ["--private", "add-tag", "--if-folder-identifier", FOLDER, "--", UUID, "a", "#b", "-c"]),
        ("notesctl_remove_tags", {"note_uuid": UUID, "folder_identifier": FOLDER, "tags": ["a"]}, ["--private", "remove-tag", "--if-folder-identifier", FOLDER, "--", UUID, "a"]),
        ("notesctl_checklist_add", {"note_uuid": UUID, "folder_identifier": FOLDER, "items": ["x", "--done"], "checked": True}, ["--private", "checklist", "--if-folder-identifier", FOLDER, "--checked", "--", UUID, "x", "--done"]),
        ("notesctl_check", {"note_uuid": UUID, "folder_identifier": FOLDER, "index": 1}, ["--private", "check", "--if-folder-identifier", FOLDER, "--index=1", "--", UUID]),
        ("notesctl_check", {"note_uuid": UUID, "folder_identifier": FOLDER, "index": 1, "expected_text": "-eggs"}, ["--private", "check", "--if-folder-identifier", FOLDER, "--index=1", "--expect-text=-eggs", "--", UUID]),
        ("notesctl_uncheck", {"note_uuid": UUID, "folder_identifier": FOLDER, "match": "Todo"}, ["--private", "uncheck", "--if-folder-identifier", FOLDER, "--match=Todo", "--", UUID]),
        ("notesctl_pin", {"note_uuid": UUID, "folder_identifier": FOLDER}, ["--private", "pin", "--if-folder-identifier", FOLDER, "--", UUID]),
        ("notesctl_unpin", {"note_uuid": UUID, "folder_identifier": FOLDER}, ["--private", "unpin", "--if-folder-identifier", FOLDER, "--", UUID]),
        ("notesctl_preview_trash", {"note_uuid": UUID, "folder_identifier": FOLDER}, ["--private", "delete", UUID, "--if-folder-identifier", FOLDER, "--preserve-attachments", "--dry-run"]),
        ("notesctl_trash", {"note_uuid": UUID, "folder_identifier": FOLDER, "revision_before": "R"}, ["--private", "delete", UUID, "--if-folder-identifier", FOLDER, "--preserve-attachments", "--if-revision", "R"]),
        ("notesctl_run", {"args": ["stats"]}, ["stats"]),
        ("notesctl_doctor", {}, ["doctor"]),
        ("notesctl_doctor", {"verbose": True}, ["doctor", "--verbose"]),
        ("notesctl_folders", {}, ["folders", "--tree"]),
    ],
)
def test_argv_builders_match_the_cli_grammar(name: str, arguments: dict, expected: list[str]) -> None:
    spec = TOOLS_BY_NAME[name]
    assert spec.argv(validate_arguments(spec.input_schema, arguments)) == expected


def test_arguments_are_validated_and_coerced() -> None:
    search = TOOLS_BY_NAME["notesctl_search"].input_schema
    with pytest.raises(JsonRpcError, match="Missing required argument: query"):
        validate_arguments(search, {})
    with pytest.raises(JsonRpcError, match="limit must be at least 1"):
        validate_arguments(search, {"query": "x", "limit": 0})
    with pytest.raises(JsonRpcError, match="Unknown argument: bogus"):
        validate_arguments(search, {"query": "x", "bogus": 1})
    with pytest.raises(JsonRpcError, match="NUL"):
        validate_arguments(search, {"query": "bad\x00query"})
    assert validate_arguments(search, {"query": "x", "limit": "5"})["limit"] == 5
    check = TOOLS_BY_NAME["notesctl_check"].input_schema
    normalized = validate_arguments(check, {"note_uuid": UUID, "folder_identifier": FOLDER, "index": "1"})
    assert normalized["index"] == 1
    with pytest.raises(JsonRpcError) as caught:
        validate_arguments(check, {"note_id": UUID, "index": 1})
    assert caught.value.code == INVALID_PARAMS and "note_uuid" in str(caught.value)
    attachments = TOOLS_BY_NAME["notesctl_attachments"].input_schema
    assert validate_arguments(attachments, {"note_id": 7, "first_image": "yes"})["first_image"] is True
    with pytest.raises(JsonRpcError, match="position must be one of"):
        validate_arguments(
            TOOLS_BY_NAME["notesctl_add_content"].input_schema,
            {"note_uuid": UUID, "folder_identifier": FOLDER, "position": "middle", "blocks": BLOCKS, "revision_before": "R"},
        )


def test_attach_tools_pass_the_staged_copy_and_keep_dashes_as_values() -> None:
    from notesctl.mcp.catalog import STAGED_FILE

    staged = {"path": "/tmp/notesctl-mcp-attach-x/attachment", "filename": "-report.pdf"}
    attach = TOOLS_BY_NAME["notesctl_attach_file"]
    arguments = validate_arguments(attach.input_schema, {"note_uuid": UUID, "folder_identifier": FOLDER, "data_base64": "eA==", "uti": "com.adobe.pdf"})
    assert attach.argv({**arguments, STAGED_FILE: staged}) == [
        "--private", "attach", "--id", UUID, "--if-folder-identifier", FOLDER,
        "--file", staged["path"], "--filename=-report.pdf", "--uti=com.adobe.pdf",
    ]
    create = TOOLS_BY_NAME["notesctl_create_with_attachment"]
    arguments = validate_arguments(create.input_schema, {"title": "-T", "folder": "Work", "mac_path": "/x"})
    assert create.argv({**arguments, STAGED_FILE: staged}) == [
        "--private", "attach", "--title=-T", "--folder=Work", "--file", staged["path"], "--filename=-report.pdf",
    ]
    with pytest.raises(JsonRpcError, match="Unknown argument: _staged_file"):
        validate_arguments(attach.input_schema, {"note_uuid": UUID, "folder_identifier": FOLDER, STAGED_FILE: staged})


def test_a_preserved_revision_token_must_be_passed_unchanged() -> None:
    add = TOOLS_BY_NAME["notesctl_add_content"]
    base = {"note_uuid": UUID, "folder_identifier": FOLDER, "position": "append", "blocks": BLOCKS}
    for broken in ("attachments-v1:R", "attachments-v1:|D", "attachments-v1:R|D|E", "attachments-v1:R|"):
        with pytest.raises(JsonRpcError, match="revision_before is malformed"):
            add.argv(validate_arguments(add.input_schema, {**base, "revision_before": broken}))
    shape = TOOLS_BY_NAME["notesctl_preview_add_content"].shape_result
    planned = {"status": "planned", "revisionBefore": "R", "preserveAttachments": True, "attachmentSnapshotDigest": "D"}
    assert shape(planned)["revisionBefore"] == "attachments-v1:R|D"
    assert shape({"status": "planned", "revisionBefore": "R"}) == {"status": "planned", "revisionBefore": "R"}


def test_numeric_note_ids_are_accepted_as_strings() -> None:
    show = TOOLS_BY_NAME["notesctl_show"]
    assert validate_arguments(show.input_schema, {"note_id": 5})["note_id"] == "5"
    assert validate_arguments(show.input_schema, {"note_id": 7.0})["note_id"] == "7"
    with pytest.raises(JsonRpcError, match="note_id must be a string"):
        validate_arguments(show.input_schema, {"note_id": True})


@pytest.mark.parametrize("name", ["notesctl_add_content", "notesctl_apply_edit", "notesctl_trash"])
def test_apply_tools_refuse_an_empty_revision(name: str) -> None:
    spec = TOOLS_BY_NAME[name]
    arguments = {"note_uuid": UUID, "folder_identifier": FOLDER, "revision_before": ""}
    if name == "notesctl_add_content":
        arguments.update({"position": "append", "blocks": BLOCKS})
    if name == "notesctl_apply_edit":
        arguments["operations"] = OPERATIONS
    with pytest.raises(JsonRpcError, match="revision_before must not be empty"):
        validate_arguments(spec.input_schema, arguments)
    argv = spec.argv(validate_arguments(spec.input_schema, {**arguments, "revision_before": "R"}))
    assert argv[-2:] == ["--if-revision", "R"]


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("notesctl_create", {"title": "-draft", "folder": "-Inbox", "account": "-Mac", "blocks": BLOCKS}, {"title": "-draft", "folder": "-Inbox", "account": "-Mac"}),
        ("notesctl_import_markdown", {"markdown": "---", "title": "-t", "folder": "-f"}, {"text": "---", "title": "-t", "folder": "-f"}),
        ("notesctl_mkfolder", {"name": "-Archive", "account": "-Mac", "parent": "-P"}, {"name": "-Archive", "account": "-Mac", "parent": "-P"}),
        ("notesctl_move", {"note_id": UUID, "folder": "-Archive"}, {"folder": "-Archive"}),
        ("notesctl_check", {"note_uuid": UUID, "folder_identifier": FOLDER, "match": "-ish"}, {"match": "-ish"}),
        ("notesctl_search", {"query": "x", "folder": "-Inbox"}, {"folder": "-Inbox"}),
        ("notesctl_recent", {"folder": "-Inbox"}, {"folder": "-Inbox"}),
        ("notesctl_links", {"folder": "-Inbox", "account": "-Mac"}, {"folder": "-Inbox", "account": "-Mac"}),
    ],
)
def test_text_values_that_start_with_a_dash_stay_values(name: str, arguments: dict, expected: dict) -> None:
    from notesctl.cli import build_parser

    spec = TOOLS_BY_NAME[name]
    parsed = build_parser().parse_args(spec.argv(validate_arguments(spec.input_schema, arguments)))
    assert {key: getattr(parsed, key) for key in expected} == expected


def test_search_keeps_a_leading_dash_query_as_the_value_and_refuses_quoted_accounts() -> None:
    search = TOOLS_BY_NAME["notesctl_search"]
    assert search.argv(validate_arguments(search.input_schema, {"query": "-urgent", "limit": 3})) == ["search", "--limit=3", "--query=-urgent"]
    assert search.argv(validate_arguments(search.input_schema, {"query": "x", "account": "iCloud"})) == ["search", '--query=account:"iCloud" AND (x)']
    with pytest.raises(JsonRpcError, match="account must not contain double quotes"):
        search.argv(validate_arguments(search.input_schema, {"query": "x", "account": 'A" OR tag:"y'}))


def test_widget_actions_target_catalog_tools_with_exact_placeholders() -> None:
    for tool in TOOLS:
        assert tool.actions == actions_for_tool(tool.name)
        for action in tool.actions:
            assert action["toolName"] == "ui/open-link" or action["toolName"] in TOOLS_BY_NAME
    assert [item["id"] for item in TOOLS_BY_NAME["notesctl_search"].actions] == ["view_note", "open_in_notes"]
    assert [item["id"] for item in TOOLS_BY_NAME["notesctl_recent"].actions] == ["view_note", "open_in_notes"]
    show = {item["id"]: item for item in TOOLS_BY_NAME["notesctl_show"].actions}
    assert list(show) == ["view_note", "open_in_notes", "check_item", "uncheck_item"]
    assert show["view_note"]["arguments"] == {"note_id": "{identifier}"}
    assert show["check_item"]["arguments"] == {
        "note_uuid": "{identifier}",
        "folder_identifier": "{folderIdentifier}",
        "index": "{index}",
        "expected_text": "{text}",
    }
    assert show["uncheck_item"]["arguments"] == show["check_item"]["arguments"]
    assert show["open_in_notes"]["arguments"]["url"] == "applenotes://showNote?identifier={identifier}"
    for name, action_id in (
        ("notesctl_preview_edit", "apply_edit"),
        ("notesctl_preview_add_content", "apply_add_content"),
        ("notesctl_preview_trash", "apply_trash"),
    ):
        (action,) = TOOLS_BY_NAME[name].actions
        assert action["id"] == action_id
        assert action["placement"] == "result"
        assert action["arguments"]["revision_before"] == "{revisionBefore}"
        assert action["requiredRowFields"] == ["revisionBefore"]


def test_apply_actions_send_the_previewed_arguments_plus_revision_before() -> None:
    # The edit and compose receipts carry neither the request nor the folder, so
    # Apply fills everything but revision_before from the preview's own arguments.
    for preview, apply in (("notesctl_preview_edit", "notesctl_apply_edit"), ("notesctl_preview_add_content", "notesctl_add_content")):
        (action,) = TOOLS_BY_NAME[preview].actions
        assert action["toolName"] == apply
        required = TOOLS_BY_NAME[apply].input_schema["required"]
        assert sorted(action["arguments"]) == sorted(required)
        replayed = [key for key in action["arguments"] if key != "revision_before"]
        assert sorted(replayed) == sorted(TOOLS_BY_NAME[preview].input_schema["required"])
        assert {key: action["arguments"][key] for key in replayed} == {key: "{toolInput." + key + "}" for key in replayed}
        assert action["requiredToolInputFields"] == replayed


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("notesctl_create", {"title": "T", "blocks": [{"type": "attachment", "file": "~/.ssh/id_ed25519"}]}),
        ("notesctl_create", {"title": "T", "blocks": [{"type": "attachment", "pasteboard": True}]}),
        ("notesctl_create", {"title": "T", "blocks": [{"type": "body", "text": "x", "filePath": "/etc/hosts"}]}),
        (
            "notesctl_preview_add_content",
            {"note_uuid": UUID, "folder_identifier": FOLDER, "position": "append", "blocks": [{"type": "attachment", "file": "/etc/hosts"}]},
        ),
        (
            "notesctl_preview_edit",
            {
                "note_uuid": UUID,
                "folder_identifier": FOLDER,
                "operations": [
                    {
                        "op": "replace",
                        "selector": {"kind": "text", "text": "a"},
                        "replacement": {"blocks": [{"type": "attachment", "pasteboard": True}]},
                    }
                ],
            },
        ),
    ],
)
def test_content_tools_refuse_local_file_and_clipboard_input(name: str, arguments: dict) -> None:
    spec = TOOLS_BY_NAME[name]
    with pytest.raises(JsonRpcError, match="must not contain attachment blocks") as caught:
        spec.argv(validate_arguments(spec.input_schema, arguments))
    assert caught.value.code == INVALID_PARAMS


def test_move_refuses_a_numeric_id_it_cannot_route() -> None:
    move = TOOLS_BY_NAME["notesctl_move"]
    with pytest.raises(JsonRpcError, match="note UUID"):
        move.argv(validate_arguments(move.input_schema, {"note_id": "12", "folder": "Work"}))


def test_mcp_link_blocks_are_plain_links_unless_rich_links_are_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    from notesctl import compose, preferences

    create = TOOLS_BY_NAME["notesctl_create"]
    link = {"type": "link", "url": "https://example.com/page"}
    argv = create.argv(validate_arguments(create.input_schema, {"title": "T", "blocks": [link]}))
    [block] = json.loads(argv[argv.index("--blocks") + 1])
    # A rich card would make this Mac download the page; a plain link does not.
    assert block == {**link, "linkMode": "hyperlink", "text": "https://example.com/page"}
    assert compose.normalize_blocks([block])[0]["linkMode"] == "hyperlink"
    rich = {**link, "linkMode": "rich"}
    with pytest.raises(JsonRpcError, match="mcp.rich-links") as caught:
        create.argv(validate_arguments(create.input_schema, {"title": "T", "blocks": [rich]}))
    assert caught.value.code == INVALID_PARAMS
    assert create.descriptor()["annotations"]["openWorldHint"] is False

    monkeypatch.setattr("notesctl.mcp.catalog.preferences.get", lambda key, default=None: key == preferences.MCP_RICH_LINKS)
    argv = create.argv(validate_arguments(create.input_schema, {"title": "T", "blocks": [rich]}))
    assert json.loads(argv[argv.index("--blocks") + 1]) == [rich]
    assert create.descriptor()["annotations"]["openWorldHint"] is True
    assert TOOLS_BY_NAME["notesctl_search"].descriptor()["annotations"]["openWorldHint"] is False


def test_sync_status_needs_exactly_one_target() -> None:
    tool = TOOLS_BY_NAME["notesctl_sync_status"]
    assert tool.read_only
    for arguments in ({}, {"note_id": "9", "receipt": "R"}, {"wait": 5}):
        with pytest.raises(JsonRpcError, match="either note_id or receipt"):
            tool.argv(arguments)
    with pytest.raises(JsonRpcError):
        validate_arguments(tool.input_schema, {"note_id": "9", "wait": 31})
