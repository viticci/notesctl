"""The advertised shape of edit operations matches what editing accepts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from notesctl import editing
from notesctl.mcp.catalog import TOOLS_BY_NAME
from notesctl.mcp.plugin import Plugin
from notesctl.mcp.schema import validate_arguments
from tests.mcp.schema import validate_jsonschema

UUID = "0A1B2C3D-0000-4000-8000-000000000042"
PREVIEW = TOOLS_BY_NAME["notesctl_preview_edit"]
APPLY = TOOLS_BY_NAME["notesctl_apply_edit"]
BLOCK = {"type": "body", "text": "New"}
TEXT = {"kind": "text", "text": "Old"}
VALID = [
    *json.loads((Path(__file__).parents[2] / "examples" / "edit.json").read_text())["operations"],
    {"selector": TEXT, "replacement": {"text": ""}},
    {"selector": {**TEXT, "scope": "all", "match": "substring", "occurrence": 2}, "replacement": {"text": "N"},
     "expectedCount": 2},
    {"selector": TEXT, "replacement": {"runs": [{
        "text": "N", "bold": True, "italic": False, "underline": True, "strikethrough": True,
        "highlight": "Mint", "color": "#FF0000", "link": "https://example.com", "superscript": -1}]}},
    {"selector": {"kind": "blank", "style": "checklist"}, "replacement": {"blocks": []}},
    {"op": "insert_after", "selector": {"kind": "styled", "style": "heading"}, "replacement": {"blocks": [BLOCK]}},
]
# Shorthands and nulls the parser has always taken.
LENIENT = [
    {"selector": TEXT, "replacement": {"runs": ["bare", {"text": "N", "color": None, "extra": 1}]}},
    {"selector": TEXT, "replacement": {"blocks": ["bare", {"type": "paragraph", "text": "N", "runs": None}]}},
]


def _arguments(spec, operations):
    arguments = {"note_uuid": UUID, "folder_identifier": "F", "operations": operations}
    return {**arguments, "revision_before": "R"} if spec is APPLY else arguments


def _accepted(operations) -> bool:
    editing.build_edit_payload(UUID, operations_json=json.dumps(operations), dry_run=True)
    return True


@pytest.mark.parametrize("schema", [
    PREVIEW.input_schema, APPLY.input_schema, Plugin.compact_schema(PREVIEW.input_schema),
])
def test_valid_operations_fit_every_advertised_schema(schema):
    arguments = {"note_uuid": UUID, "folder_identifier": "F", "operations": VALID, "revision_before": "R"}
    assert not validate_jsonschema({k: v for k, v in arguments.items() if k in schema["properties"]}, schema)
    assert all(_accepted([operation]) for operation in VALID)


@pytest.mark.parametrize("spec", [PREVIEW, APPLY])
def test_the_server_passes_every_accepted_shape_through_unchanged(spec):
    for operation in VALID + LENIENT:
        assert _accepted([operation])
        argv = spec.argv(validate_arguments(spec.input_schema, _arguments(spec, [operation])))
        assert json.loads(argv[argv.index("--operations") + 1]) == [operation]


def test_the_schema_names_the_fields_and_values_editing_takes():
    operation = PREVIEW.descriptor()["inputSchema"]["properties"]["operations"]["items"]
    fields = operation["properties"]
    selector = fields["selector"]["properties"]
    assert set(fields) == editing._OPERATION_KEYS
    assert set(selector) == editing._TEXT_SELECTOR_KEYS | editing._BLANK_SELECTOR_KEYS
    assert set(fields["replacement"]["properties"]) == editing._REPLACEMENT_KEYS
    assert selector["style"]["enum"] == list(editing.STYLED_STYLES)
    # Filling in the advertised defaults changes nothing.
    filled = {"selector": TEXT, "replacement": {"text": "N"},
              **{name: spec["default"] for name, spec in fields.items() if "default" in spec}}
    assert not any("default" in spec for spec in selector.values())
    plain = {"selector": TEXT, "replacement": {"text": "N"}}
    build = lambda op: editing.build_edit_payload(UUID, operations_json=json.dumps([op]))  # noqa: E731
    assert build(filled) == build(plain)


def test_the_schema_avoids_what_some_clients_reject():
    def walk(node):
        assert not {"oneOf", "anyOf", "allOf", "$ref", "const", "additionalProperties"} & set(node)
        assert isinstance(node["type"], str)
        assert all(isinstance(value, str) for value in node.get("enum", []))
        for child in [*node.get("properties", {}).values(), *([node["items"]] if "items" in node else [])]:
            walk(child)

    walk(PREVIEW.input_schema["properties"]["operations"])


@pytest.mark.parametrize("kind", ["blank", "styled"])
def test_a_rejected_style_lists_the_allowed_ones(kind):
    operation = {"op": "insert_after", "selector": {"kind": kind, "style": "title"}, "replacement": {"blocks": [BLOCK]}}
    with pytest.raises(ValueError, match=", ".join(editing.BLANK_STYLES)):
        _accepted([operation])
