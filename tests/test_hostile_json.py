"""Regression tests for hostile user JSON and recursive query input."""

from __future__ import annotations

import io
import json
import re
import sys

import pytest

from notesctl import cli, compose, editing, private as private_mod
from notesctl.input_io import MAX_USER_JSON_DEPTH, load_user_json
from notesctl.search_query import MAX_QUERY_NESTING, QueryError, parse_query
from notesctl.template_schema import TemplateValidationError, validate_template


NOTE_UUID = "00000000-0000-0000-0000-000000000001"


def _compose(document: dict) -> dict:
    return compose.parse_compose_input(
        doc_json=json.dumps(document),
        blocks_json=None,
        stdin_text=None,
        flags={},
    )


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"type": ["body"], "text": "x"}, "'type' must be a non-empty string"),
        (
            {"type": "link", "url": "https://example.com", "mode": []},
            "linkMode [] must be one of",
        ),
        (
            {"type": "body", "runs": [{"text": "x", "highlight": {}}]},
            "run highlight {} is invalid",
        ),
    ],
)
def test_compose_wrong_json_types_are_validation_errors(block, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        _compose({"title": "T", "blocks": [block]})


@pytest.mark.parametrize(
    ("template", "path"),
    [
        (
            {"schemaVersion": 1, "rules": {"block.body": {"mode": []}}},
            "$.rules.block.body.mode",
        ),
        (
            {
                "schemaVersion": 1,
                "rules": {"block.body": {"mode": "plain", "join": {}}},
            },
            "$.rules.block.body.join",
        ),
        ({"schemaVersion": 1, "assets": {"mode": []}}, "$.assets.mode"),
        (
            {"schemaVersion": 1, "assets": {"pathStyle": {}}},
            "$.assets.pathStyle",
        ),
        (
            {"schemaVersion": 1, "inlineOrder": [["bold"]]},
            "$.inlineOrder[0]",
        ),
    ],
)
def test_template_enum_containers_report_the_exact_schema_path(template, path):
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(template)

    assert path in {item["path"] for item in caught.value.errors}


def test_all_user_document_loaders_reject_deep_json_without_recursing():
    nested = "[" * 80 + "null" + "]" * 80

    with pytest.raises(ValueError, match="nesting limit"):
        compose.parse_compose_input(
            doc_json=f'{{"title":"T","blocks":[],"extra":{nested}}}',
            blocks_json=None,
            stdin_text=None,
            flags={},
        )
    with pytest.raises(ValueError, match="nesting limit"):
        editing.build_edit_payload(
            NOTE_UUID,
            operations_json=nested,
        )
    with pytest.raises(TemplateValidationError) as caught:
        value: object = None
        for _ in range(80):
            value = [value]
        validate_template({"schemaVersion": 1, "extra": value})
    assert caught.value.errors == [
        {"path": "$", "message": "must not exceed 64 levels of JSON nesting"}
    ]


def test_shared_json_nesting_limit_accepts_64_containers_and_rejects_65():
    at_limit = "[" * MAX_USER_JSON_DEPTH + "null" + "]" * MAX_USER_JSON_DEPTH
    over_limit = (
        "[" * (MAX_USER_JSON_DEPTH + 1)
        + "null"
        + "]" * (MAX_USER_JSON_DEPTH + 1)
    )

    assert isinstance(load_user_json(at_limit, label="test document"), list)
    with pytest.raises(ValueError, match="64-level JSON nesting limit"):
        load_user_json(over_limit, label="test document")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_shared_json_loader_rejects_non_finite_numbers(constant):
    with pytest.raises(ValueError, match=rf"not valid JSON:.*{constant}"):
        load_user_json(f'{{"value":{constant}}}', label="test document")


@pytest.mark.parametrize(
    "document",
    [
        {"title": "T", "blocks": [{"type": ["body"], "text": "x"}]},
        {
            "title": "T",
            "blocks": [
                {"type": "link", "url": "https://example.com", "linkMode": []}
            ],
        },
        {
            "title": "T",
            "blocks": [
                {"type": "body", "runs": [{"text": "x", "highlight": []}]}
            ],
        },
    ],
)
def test_compose_json_cli_never_emits_a_traceback(
    document,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(document)))

    assert cli.main(["--json", "compose"]) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert captured.err == ""


def test_deep_template_cli_error_is_structured_and_stderr_free(
    monkeypatch,
    capsys,
):
    nested = "[" * 80 + "null" + "]" * 80
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(f'{{"schemaVersion":1,"extra":{nested}}}'),
    )

    assert cli.main(["--json", "template", "validate"]) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_template"
    assert payload["errors"] == [
        {"path": "$", "message": "must not exceed 64 levels of JSON nesting"}
    ]
    assert captured.err == ""


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["compose"], "invalid_request"),
        (["template", "validate"], "invalid_template"),
    ],
)
def test_extreme_decoder_nesting_never_escapes_the_json_cli(
    argv,
    code,
    monkeypatch,
    capsys,
):
    document = "[" * 10_000 + "null" + "]" * 10_000
    monkeypatch.setattr(sys, "stdin", io.StringIO(document))

    assert cli.main(["--json", *argv]) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == code
    if code == "invalid_template":
        assert payload["errors"] == [
            {"path": "$", "message": "must not exceed 64 levels of JSON nesting"}
        ]
    else:
        assert "nesting limit" in payload["message"]
    assert captured.err == ""


@pytest.mark.parametrize(
    ("template", "path"),
    [
        (
            {"schemaVersion": 1, "rules": {"block.body": {"mode": []}}},
            "$.rules.block.body.mode",
        ),
        (
            {
                "schemaVersion": 1,
                "rules": {"block.body": {"mode": "plain", "join": []}},
            },
            "$.rules.block.body.join",
        ),
        ({"schemaVersion": 1, "assets": {"mode": []}}, "$.assets.mode"),
        (
            {"schemaVersion": 1, "assets": {"pathStyle": []}},
            "$.assets.pathStyle",
        ),
    ],
)
def test_template_type_errors_are_structured_and_stderr_free(
    template,
    path,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(template)))

    assert cli.main(["--json", "template", "validate"]) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_template"
    assert path in {item["path"] for item in payload["errors"]}
    assert captured.err == ""


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            [
                "--private",
                "add-table",
                NOTE_UUID,
                "--rows",
                '{"not":"rows"}',
            ],
            "must be a non-empty JSON array of arrays",
        ),
        (
            ["--private", "add-table", NOTE_UUID, "--rows", ""],
            "is not valid JSON",
        ),
        (
            [
                "--private",
                "smart-folder",
                "create",
                "Hostile",
                "--query-json",
                "[[]]",
            ],
            "must be a JSON object",
        ),
    ],
)
def test_other_json_write_inputs_validate_before_private_helper_probe(
    argv,
    message,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(
        private_mod,
        "require_private",
        lambda _enabled: pytest.fail("invalid JSON reached the private-helper probe"),
    )

    assert cli.main(["--json", *argv]) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["code"] == "invalid_request"
    assert message in payload["message"]
    assert captured.err == ""


def test_boolean_query_depth_is_bounded_before_recursive_descent():
    query = "(" * (MAX_QUERY_NESTING + 1) + "x" + ")" * (MAX_QUERY_NESTING + 1)

    with pytest.raises(QueryError, match="nesting limit"):
        parse_query(query)


def test_deep_boolean_query_cli_error_is_structured_and_stderr_free(
    monkeypatch,
    capsys,
):
    query = "(" * (MAX_QUERY_NESTING + 1) + "x" + ")" * (MAX_QUERY_NESTING + 1)

    class Store:
        MAX_SEARCH_SCAN = 10000
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def search_report(self, text, **_kwargs):
            parse_query(text)
            return []

    monkeypatch.setattr(cli, "NotesStore", Store)

    assert cli.main(["--json", "search", "--query", query]) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert "nesting limit" in payload["message"]
    assert captured.err == ""
