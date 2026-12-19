"""MCP Apps metadata: media-type matching, linkage gating, hints, sandbox policy, show shaping."""

from __future__ import annotations

from notesctl.mcp import APPS_EXTENSION, APPS_MIME_TYPE, UI_META_KEY, UI_RESOURCE_URI
from notesctl.mcp import apps_metadata as apps
from notesctl.mcp.catalog import TOOLS_BY_NAME
from notesctl.mcp.results import shape_show_result
from notesctl.mcp.schema import validate_arguments
from tests.mcp.contract import checklist_rows


def test_html_app_media_type_accepts_every_legal_spelling() -> None:
    for raw in (
        "text/html;profile=mcp-app",
        "text/html; profile=mcp-app",
        'text/html;profile="mcp-app"',
        "TEXT/HTML;PROFILE=mcp-app",
        "text/html;profile=mcp-app;charset=utf-8",
        "text/html; charset=UTF-8; profile=mcp-app",
        'TEXT/HTML; Profile="mcp-app"',
    ):
        assert apps.is_html_app_media_type(raw), raw
    for raw in (
        "text/html",
        "text/html;charset=utf-8",
        "text/html;profile=mcp-app-v2",
        "text/html;profile=MCP-APP",
        "application/json;profile=mcp-app",
        "text/plain;profile=mcp-app",
        "",
    ):
        assert not apps.is_html_app_media_type(raw), raw
    assert apps.client_supports_html_app({"extensions": {APPS_EXTENSION: {"mimeTypes": ['text/html; profile="mcp-app"']}}})
    assert not apps.client_supports_html_app({"extensions": {APPS_EXTENSION: {"mimeTypes": ["text/html"]}}})
    assert not apps.client_supports_html_app({"extensions": {APPS_EXTENSION: {}}})
    assert not apps.client_supports_html_app(None)


def test_linkage_is_gated_by_era_and_apps_support() -> None:
    full = apps.tool_ui_meta(apps=True, legacy_aliases=False)
    assert full["ui"] == {"resourceUri": UI_RESOURCE_URI, "visibility": ["model", "app"]}
    assert full["ui/resourceUri"] == UI_RESOURCE_URI
    assert full["openai/outputTemplate"] == UI_RESOURCE_URI
    assert full["openai/widgetAccessible"] is True
    aliases = apps.tool_ui_meta(apps=False, legacy_aliases=True)
    assert "ui" not in aliases and aliases["ui/resourceUri"] == UI_RESOURCE_URI
    assert apps.tool_ui_meta(apps=False, legacy_aliases=False) == {}
    assert apps.result_ui_meta(TOOLS_BY_NAME["notesctl_search"], apps=False, legacy_aliases=False) == {}


def test_result_hints_use_the_frozen_keys() -> None:
    meta = apps.result_ui_meta(TOOLS_BY_NAME["notesctl_search"], apps=True, legacy_aliases=False)
    assert meta["ui"]["resourceUri"] == UI_RESOURCE_URI
    hints = meta[UI_META_KEY]
    assert set(hints) == {"version", "profile", "toolTitle", "toolName", "capability", "category", "accent", "table", "groups", "change", "actions"}
    assert hints["profile"] == "noteRows" and hints["capability"] == "readOnly"
    assert hints["accent"] == apps.NOTE_ACCENT
    assert hints["table"] is apps.NOTE_TABLE
    assert {"modifiedCheckpoint", "textDecoded", "folderIdentifier", "deepLink"} <= set(apps.NOTE_TABLE["hiddenColumns"])
    assert hints["change"]["previewActions"] == ["planned"]
    assert hints["actions"][0]["toolName"] == "notesctl_show"


def test_resource_descriptor_and_content_share_the_sandbox_policy() -> None:
    descriptor = apps.resource_descriptor()
    content = apps.resource_content_meta()
    assert descriptor["uri"] == UI_RESOURCE_URI and descriptor["mimeType"] == APPS_MIME_TYPE
    assert descriptor["_meta"]["ui"] is apps.UI_POLICY and content["ui"] is apps.UI_POLICY
    assert apps.UI_POLICY["csp"] == {"connectDomains": [], "resourceDomains": []}
    assert apps.UI_POLICY["permissions"] == {"clipboardWrite": {}}
    assert content["openai/widgetCSP"] == {"connect_domains": [], "resource_domains": []}
    assert descriptor["_meta"]["notesctl/widgetSha256"] == apps.widget_sha256()


def test_show_shaping_strips_paths_and_stamps_checkable_rows() -> None:
    note = shape_show_result(
        {
            "identifier": "0A1B2C3D-0000-4000-8000-000000000042",
            "folderIdentifier": "Folder-Notes",
            "title": "Tasks",
            "firstImage": {"path": "/private/Notes/secret.jpg", "identifier": "IMG"},
            "attachments": [{"paths": ["/private/Notes/secret.jpg"], "identifier": "IMG"}],
            "blocks": [
                {"style": "checklist", "text": "Done", "checked": True},
                {"style": "body", "text": "plain"},
                {"style": "checklist", "items": ["Todo", {"text": "Later", "checked": False}]},
            ],
        }
    )
    assert "path" not in note["firstImage"] and "paths" not in note["attachments"][0]
    rows = checklist_rows(note)
    assert [(row["text"], row["checked"], row["index"]) for row in rows] == [("Done", True, 0), ("Todo", False, 1), ("Later", False, 2)]
    for row in rows:
        assert row["identifier"] == note["identifier"] and row["folderIdentifier"] == "Folder-Notes"
    check = TOOLS_BY_NAME["notesctl_show"].actions[2]
    arguments = {key: rows[1][value.strip("{}")] for key, value in check["arguments"].items()}
    assert validate_arguments(TOOLS_BY_NAME["notesctl_check"].input_schema, arguments) == {
        "note_uuid": note["identifier"],
        "folder_identifier": "Folder-Notes",
        "index": 1,
        "expected_text": "Todo",
    }
    assert shape_show_result({"status": "error", "message": "x"}) == {"status": "error", "message": "x"}


def test_show_shaping_numbers_checklist_items_the_way_notes_check_does() -> None:
    # The native check helper numbers every checklist paragraph, empty ones included,
    # so an empty item gets no index (and no Check action) but still shifts the rest.
    note = shape_show_result(
        {
            "identifier": "0A1B2C3D-0000-4000-8000-000000000042",
            "folderIdentifier": "Folder-Notes",
            "blocks": [
                {"style": "checklist", "text": "Buy milk", "checked": True},
                {"style": "checklist", "text": "", "checked": False},
                {"style": "checklist", "text": " ", "checked": False},
                {"style": "checklist", "items": ["", "Call mom", {"text": "", "checked": False}, {"text": "Pay rent"}]},
            ],
        }
    )
    rows = checklist_rows(note)
    assert [(row["text"], row.get("index")) for row in rows] == [
        ("Buy milk", 0),
        ("", None),
        (" ", 2),
        ("", None),
        ("Call mom", 4),
        ("", None),
        ("Pay rent", 6),
    ]
    assert note["blocks"][1] == {"style": "checklist", "text": "", "checked": False}
    assert note["blocks"][3]["items"][0] == {"text": "", "checked": False}
    check = next(action for action in TOOLS_BY_NAME["notesctl_show"].actions if action["id"] == "check_item")
    assert "index" in check["requiredRowFields"]
    checkable = [all(row.get(field) is not None for field in check["requiredRowFields"]) for row in rows]
    assert checkable == [True, False, True, False, True, False, True]
