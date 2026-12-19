from __future__ import annotations

import io
import json
import os

import pytest

from notesctl import cli
from notesctl import editing
from notesctl import private as private_mod


NOTE_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CANONICAL_NOTE_UUID = NOTE_UUID.upper()


def text_operation(**overrides):
    operation = {
        "op": "replace",
        "selector": {"kind": "text", "text": "old"},
        "replacement": {"text": "new"},
        "expectedCount": 1,
    }
    operation.update(overrides)
    return operation


def attachment_operation(path: str, **overrides):
    operation = {
        "op": "replace",
        "selector": {
            "kind": "attachment",
            "identifier": "opaque-attachment-id",
            "expectedUti": "public.png",
        },
        "replacement": {
            "blocks": [{"type": "attachment", "file": path, "filename": "new.png"}]
        },
        "expectedCount": 1,
    }
    operation.update(overrides)
    return operation


def build_operations(operations):
    return editing.build_edit_payload(NOTE_UUID, operations_json=json.dumps(operations))


def test_shorthand_normalizes_exact_private_payload():
    payload = editing.build_edit_payload(
        NOTE_UUID,
        old="iOS 26",
        new="iOS 27",
        scope="title",
        expected_count=2,
        if_revision="r1:abc",
        dry_run=True,
    )

    assert payload == {
        "action": "edit_note",
        "schemaVersion": 1,
        "identifier": CANONICAL_NOTE_UUID,
        "dryRun": True,
        "ifRevision": "r1:abc",
        "operations": [
            {
                "op": "replace",
                "selector": {"kind": "text", "text": "iOS 26", "scope": "title"},
                "replacement": {"text": "iOS 27"},
                "expectedCount": 2,
            }
        ],
    }


def test_shorthand_defaults_scope_and_expected_count_and_allows_deletion():
    operation = editing.build_edit_payload(NOTE_UUID, old="remove", new="")["operations"][0]
    assert operation["selector"]["scope"] == "body"
    assert operation["expectedCount"] == 1
    assert operation["replacement"] == {"text": ""}


def test_full_document_and_bare_array_are_both_supported():
    document = {
        "schemaVersion": 1,
        "ifRevision": "r1:document",
        "dryRun": True,
        "operations": [text_operation()],
    }
    from_document = editing.build_edit_payload(NOTE_UUID, document_json=json.dumps(document))
    from_array = editing.build_edit_payload(
        NOTE_UUID, stdin_text=json.dumps([text_operation()])
    )

    assert from_document["ifRevision"] == "r1:document"
    assert from_document["dryRun"] is True
    assert from_array["operations"] == from_document["operations"]


def test_cli_flags_override_document_revision_and_promote_dry_run():
    document = {
        "schemaVersion": 1,
        "ifRevision": "r1:document",
        "dryRun": False,
        "operations": [text_operation()],
    }
    payload = editing.build_edit_payload(
        NOTE_UUID,
        document_json=json.dumps(document),
        if_revision="r1:flag",
        dry_run=True,
    )
    assert payload["ifRevision"] == "r1:flag"
    assert payload["dryRun"] is True


def test_edit_document_normalizes_native_scope_guards():
    folder = "00000000-0000-0000-0000-000000000002"
    direct = editing.build_edit_payload(
        NOTE_UUID,
        document_json=json.dumps(
            {
                "schemaVersion": 1,
                "ifFolderIdentifier": folder,
                "operations": [text_operation()],
            }
        ),
    )
    full = editing.build_edit_payload(
        NOTE_UUID,
        operations_json=json.dumps([text_operation()]),
        scope_guard={
            "notes": [
                {
                    "identifier": CANONICAL_NOTE_UUID,
                    "expectedFolderIdentifier": folder,
                }
            ],
            "folders": [],
        },
    )

    assert direct["ifFolderIdentifier"] == folder
    assert "scopeGuard" not in direct
    assert full["scopeGuard"]["notes"][0]["identifier"] == CANONICAL_NOTE_UUID


def test_edit_rejects_both_scope_guard_forms():
    with pytest.raises(ValueError, match="scopeGuard or ifFolderIdentifier"):
        editing.build_edit_payload(
            NOTE_UUID,
            operations_json=json.dumps([text_operation()]),
            if_folder_identifier="00000000-0000-0000-0000-000000000002",
            scope_guard={"notes": [], "folders": []},
        )


@pytest.mark.parametrize("flag_revision", [None, "r1:flag"])
def test_document_rejects_explicit_null_revision_even_with_flag_override(
    flag_revision,
):
    document = {
        "schemaVersion": 1,
        "ifRevision": None,
        "operations": [text_operation()],
    }

    with pytest.raises(
        ValueError,
        match="document ifRevision must be a non-empty string",
    ):
        editing.build_edit_payload(
            NOTE_UUID,
            document_json=json.dumps(document),
            if_revision=flag_revision,
        )


def test_non_system_paper_precondition_is_explicit_and_normalized():
    omitted = editing.build_edit_payload(NOTE_UUID, old="old", new="new")
    required = editing.build_edit_payload(
        NOTE_UUID,
        old="old",
        new="new",
        require_non_system_paper=True,
    )
    from_document = editing.build_edit_payload(
        NOTE_UUID,
        document_json=json.dumps(
            {
                "schemaVersion": 1,
                "requireNonSystemPaper": True,
                "operations": [text_operation()],
            }
        ),
    )

    assert "requireNonSystemPaper" not in omitted
    assert required["requireNonSystemPaper"] is True
    assert from_document["requireNonSystemPaper"] is True


def test_document_rejects_non_boolean_system_paper_precondition():
    with pytest.raises(ValueError, match="requireNonSystemPaper must be a boolean"):
        editing.build_edit_payload(
            NOTE_UUID,
            document_json=json.dumps(
                {
                    "schemaVersion": 1,
                    "requireNonSystemPaper": "true",
                    "operations": [text_operation()],
                }
            ),
        )


def test_text_replacement_reuses_compose_run_normalization():
    operation = text_operation(
        replacement={
            "runs": [
                {"text": "Bold", "bold": True, "ignored": "dropped"},
                {"text": " link", "link": "https://example.com"},
            ]
        }
    )
    replacement = build_operations([operation])["operations"][0]["replacement"]
    assert replacement == {
        "runs": [
            {"text": "Bold", "bold": True},
            {"text": " link", "link": "https://example.com"},
        ]
    }


def test_text_replacement_accepts_compose_blocks_and_empty_blocks_delete():
    operation = text_operation(
        replacement={"blocks": [{"type": "paragraph", "text": "Body"}]}
    )
    replacement = build_operations([operation])["operations"][0]["replacement"]
    deletion = build_operations(
        [text_operation(replacement={"blocks": []})]
    )["operations"][0]["replacement"]
    assert replacement == {"blocks": [{"type": "body", "text": "Body"}]}
    assert deletion == {"blocks": []}


@pytest.mark.parametrize("text", ["first\nsecond", "first\rsecond", "before\uFFFCafter"])
def test_replacement_text_rejects_paragraph_boundaries_and_attachment_glyphs(text):
    with pytest.raises(ValueError, match="cannot contain CR, LF"):
        build_operations([text_operation(replacement={"text": text})])


@pytest.mark.parametrize("text", ["first\nsecond", "first\rsecond", "before\uFFFCafter"])
def test_replacement_runs_reject_paragraph_boundaries_and_attachment_glyphs(text):
    with pytest.raises(ValueError, match="cannot contain CR, LF"):
        build_operations([text_operation(replacement={"runs": [{"text": text}]})])


def test_replacement_runs_must_produce_text():
    with pytest.raises(ValueError, match="runs must contain text"):
        build_operations([text_operation(replacement={"runs": [{"text": ""}]})])


@pytest.mark.parametrize(
    "block",
    [
        {"type": "body", "text": "first\nsecond"},
        {"type": "body", "runs": [{"text": "first\rsecond"}]},
        {"type": "bulleted", "items": ["before\uFFFCafter"]},
        {
            "type": "checklist",
            "items": [
                {"text": "first\nsecond", "runs": [{"text": "first\nsecond"}]}
            ],
        },
        {
            "type": "link",
            "mode": "hyperlink",
            "url": "https://example.com",
            "text": "first\nsecond",
        },
    ],
)
def test_replacement_blocks_stay_within_paragraph_boundaries(block):
    # Compose refuses a multi-line checklist item with its own, row-specific message.
    with pytest.raises(ValueError, match="cannot contain CR, LF|must be one line"):
        build_operations([text_operation(replacement={"blocks": [block]})])


@pytest.mark.parametrize(
    ("blocks", "message"),
    [
        ([{"type": "checklist", "items": []}], "items.*non-empty"),
        (
            [{"type": "body", "text": "Body"}, {"type": "title", "text": "Late"}],
            "title block must be the first",
        ),
        (
            [{"type": "title", "text": "One"}, {"type": "title", "text": "Two"}],
            "at most one title block",
        ),
        (
            [{"type": "body", "text": "plain", "runs": [{"text": "rich"}]}],
            "exactly one of 'text' or 'runs'",
        ),
    ],
)
def test_replacement_blocks_reuse_compose_schema_invariants(blocks, message):
    with pytest.raises(ValueError, match=message):
        build_operations([text_operation(replacement={"blocks": blocks})])


def test_single_nonempty_leading_title_block_remains_valid():
    replacement = build_operations(
        [
            text_operation(
                selector={"kind": "text", "text": "Old", "scope": "title", "match": "equals"},
                replacement={"blocks": [{"type": "title", "text": "New"}]},
            )
        ]
    )["operations"][0]["replacement"]
    assert replacement == {"blocks": [{"type": "title", "text": "New"}]}


@pytest.mark.parametrize("scope", ["body", "all"])
def test_title_block_replacement_requires_a_title_scoped_text_selector(scope):
    with pytest.raises(ValueError, match="title block requires.*scope 'title'"):
        build_operations(
            [
                text_operation(
                    selector={
                        "kind": "text",
                        "text": "Old",
                        "scope": scope,
                        "match": "equals",
                    },
                    replacement={"blocks": [{"type": "title", "text": "New"}]},
                )
            ]
        )


def test_attachment_selector_preserves_opaque_identifier_and_expected_uti(tmp_path):
    image = tmp_path / "new.png"
    image.write_bytes(b"png")
    normalized = build_operations([attachment_operation(str(image))])["operations"][0]
    assert normalized["selector"] == {
        "kind": "attachment",
        "identifier": "opaque-attachment-id",
        "expectedUti": "public.png",
    }
    assert normalized["replacement"]["blocks"][0]["file"] == str(image)


def test_attachment_replacement_accepts_empty_blocks_deletion():
    operation = {
        "op": "replace",
        "selector": {"kind": "attachment", "identifier": "opaque"},
        "replacement": {"blocks": []},
    }
    assert build_operations([operation])["operations"][0]["replacement"] == {"blocks": []}


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        ({"op": "delete", "selector": {}, "replacement": {}}, ".op must be one of replace, insert_after"),
        (
            text_operation(extra=True),
            r"unknown field\(s\): extra",
        ),
        (
            text_operation(selector={"kind": "text", "text": "old", "caseSensitive": True}),
            r"unknown field\(s\): caseSensitive",
        ),
        (
            text_operation(selector={"kind": "paragraph", "index": 1}),
            "must be 'text', 'blank', 'styled', or 'attachment'",
        ),
        (
            text_operation(replacement={"text": "x", "runs": [{"text": "y"}]}),
            "exactly one of text, runs, or blocks",
        ),
        (
            text_operation(expectedCount=0),
            "positive integer",
        ),
    ],
)
def test_operation_schema_rejects_unknown_or_invalid_fields(operation, message):
    with pytest.raises(ValueError, match=message):
        build_operations([operation])


@pytest.mark.parametrize("bad_text", [None, "", 42])
def test_text_selector_requires_nonempty_string(bad_text):
    selector = {"kind": "text", "text": bad_text}
    with pytest.raises(ValueError, match="non-empty string"):
        build_operations([text_operation(selector=selector)])


def test_text_selector_rejects_invalid_scope():
    selector = {"kind": "text", "text": "old", "scope": "document"}
    with pytest.raises(ValueError, match="scope must be one of"):
        build_operations([text_operation(selector=selector)])


@pytest.mark.parametrize(
    "text",
    ["first\nsecond", "first\rsecond", "first\r\nsecond", "before\uFFFCafter"],
)
def test_text_selector_rejects_paragraph_boundaries_and_attachment_glyphs(text):
    selector = {"kind": "text", "text": text}
    with pytest.raises(ValueError, match="must stay within one paragraph"):
        build_operations([text_operation(selector=selector)])


def test_expected_count_limit_accepts_boundary_and_rejects_above_it():
    operation = build_operations(
        [text_operation(expectedCount=editing.MAX_EXPECTED_COUNT)]
    )["operations"][0]
    assert operation["expectedCount"] == 10_000

    with pytest.raises(ValueError, match="must be at most 10000"):
        build_operations(
            [text_operation(expectedCount=editing.MAX_EXPECTED_COUNT + 1)]
        )
    with pytest.raises(ValueError, match="must be at most 10000"):
        editing.build_edit_payload(
            NOTE_UUID,
            old="old",
            new="new",
            expected_count=editing.MAX_EXPECTED_COUNT + 1,
        )


def test_attachment_selector_requires_exactly_one_expected_match():
    operation = {
        "op": "replace",
        "selector": {"kind": "attachment", "identifier": "opaque"},
        "replacement": {"blocks": []},
        "expectedCount": 2,
    }
    with pytest.raises(ValueError, match="must be 1 for attachment"):
        build_operations([operation])


def test_attachment_replacement_rejects_text_and_runs():
    base = {
        "op": "replace",
        "selector": {"kind": "attachment", "identifier": "opaque"},
    }
    for replacement in ({"text": ""}, {"runs": [{"text": "x"}]}):
        with pytest.raises(ValueError, match="must use blocks"):
            build_operations([{**base, "replacement": replacement}])


def test_attachment_replacement_rejects_pasteboard():
    operation = text_operation(
        replacement={"blocks": [{"type": "attachment", "pasteboard": True}]}
    )
    with pytest.raises(ValueError, match="pasteboard attachment replacements"):
        build_operations([operation])


def test_attachment_replacement_rejects_missing_directory_and_symlink(tmp_path):
    directory = tmp_path / "directory"
    directory.mkdir()
    regular = tmp_path / "regular.png"
    regular.write_bytes(b"png")
    symlink = tmp_path / "linked.png"
    symlink.symlink_to(regular)

    for path in (tmp_path / "missing.png", directory, symlink):
        with pytest.raises(ValueError, match="readable regular file"):
            build_operations([attachment_operation(str(path))])


def test_document_version_operations_and_ids_are_validated():
    with pytest.raises(ValueError, match="schemaVersion must be 1"):
        editing.build_edit_payload(
            NOTE_UUID,
            document_json=json.dumps({"schemaVersion": 2, "operations": [text_operation()]}),
        )
    with pytest.raises(ValueError, match="non-empty JSON array"):
        editing.build_edit_payload(
            NOTE_UUID,
            document_json=json.dumps({"schemaVersion": 1, "operations": []}),
        )
    with pytest.raises(ValueError, match=r"operations\[1\]\.id must be unique"):
        build_operations(
            [text_operation(id="same"), text_operation(id="same", selector={"kind": "text", "text": "two"})]
        )


def test_operation_limit_is_enforced():
    operations = [
        text_operation(selector={"kind": "text", "text": f"value-{index}"})
        for index in range(editing.MAX_OPERATIONS + 1)
    ]
    with pytest.raises(ValueError, match="256-operation limit"):
        build_operations(operations)


def test_note_identifier_and_input_sources_are_validated():
    with pytest.raises(ValueError, match="valid Notes UUID"):
        editing.build_edit_payload("not-a-uuid", old="old", new="new")
    with pytest.raises(ValueError, match="exactly one operation source"):
        editing.build_edit_payload(NOTE_UUID)
    with pytest.raises(ValueError, match="exactly one operation source"):
        editing.build_edit_payload(
            NOTE_UUID,
            operations_json=json.dumps([text_operation()]),
            old="old",
            new="new",
        )
    with pytest.raises(ValueError, match="both --old and --new"):
        editing.build_edit_payload(NOTE_UUID, old="old")


def test_scope_and_expected_count_are_shorthand_only():
    operations = json.dumps([text_operation()])
    with pytest.raises(ValueError, match="--scope is only valid"):
        editing.build_edit_payload(NOTE_UUID, operations_json=operations, scope="body")
    with pytest.raises(ValueError, match="--expected-count is only valid"):
        editing.build_edit_payload(NOTE_UUID, operations_json=operations, expected_count=1)


def test_bounded_file_reader_rejects_oversize_non_utf8_and_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(editing, "MAX_INPUT_BYTES", 8)
    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b"x" * 9)
    invalid = tmp_path / "invalid.json"
    invalid.write_bytes(b"\xff")
    symlink = tmp_path / "linked.json"
    symlink.symlink_to(invalid)

    with pytest.raises(ValueError, match="byte input limit"):
        editing.read_bounded_file(str(oversized))
    with pytest.raises(ValueError, match="UTF-8"):
        editing.read_bounded_file(str(invalid))
    with pytest.raises(ValueError, match="regular non-symlink file"):
        editing.read_bounded_file(str(symlink))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO creation requires POSIX")
def test_file_and_attachment_validation_reject_fifo_without_blocking(tmp_path):
    fifo = tmp_path / "input.fifo"
    os.mkfifo(fifo)

    with pytest.raises(ValueError, match="regular non-symlink file"):
        editing.read_bounded_file(str(fifo))
    with pytest.raises(ValueError, match="readable regular file"):
        build_operations([attachment_operation(str(fifo))])


def test_bounded_stream_counts_utf8_bytes(monkeypatch):
    monkeypatch.setattr(editing, "MAX_INPUT_BYTES", 3)
    assert editing.read_bounded_stream(io.StringIO("é")) == "é"
    with pytest.raises(ValueError, match="byte input limit"):
        editing.read_bounded_stream(io.StringIO("éé"))


def test_edit_requires_private_before_dispatch(capsys):
    assert cli.main(["--json", "edit", NOTE_UUID, "--old", "old", "--new", "new"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["message"] == "edit requires --private"


def test_edit_shorthand_routes_exact_payload(monkeypatch, capsys):
    calls = []
    private_flags = []
    monkeypatch.setattr(
        private_mod, "require_private", lambda enabled: private_flags.append(enabled)
    )
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload)
        or private_mod.PrivateResult("updated", {"changed": True}),
    )

    result = cli.main(
        [
            "--json",
            "--private",
            "edit",
            NOTE_UUID,
            "--old",
            "old",
            "--new",
            "new",
            "--scope",
            "all",
            "--expected-count",
            "2",
            "--if-revision",
            "r1:abc",
            "--require-non-system-paper",
        ]
    )

    assert result == 0
    assert private_flags == [True]
    assert calls[0]["action"] == "edit_note"
    assert calls[0]["identifier"] == CANONICAL_NOTE_UUID
    assert calls[0]["ifRevision"] == "r1:abc"
    assert calls[0]["requireNonSystemPaper"] is True
    assert calls[0]["operations"][0]["expectedCount"] == 2
    assert json.loads(capsys.readouterr().out)["changed"] is True


def test_edit_file_and_stdin_routes(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload)
        or private_mod.PrivateResult("planned", {"wouldChange": True}),
    )
    document = {"schemaVersion": 1, "operations": [text_operation()]}
    document_path = tmp_path / "edit.json"
    document_path.write_text(json.dumps(document), encoding="utf-8")

    assert (
        cli.main(
            [
                "--private",
                "edit",
                NOTE_UUID,
                "--file",
                str(document_path),
                "--dry-run",
            ]
        )
        == 0
    )
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps([text_operation()])))
    assert cli.main(["--private", "edit", NOTE_UUID, "--dry-run"]) == 0
    assert calls[0]["dryRun"] is True
    assert calls[1]["operations"] == calls[0]["operations"]


def test_edit_private_error_keeps_structured_json(monkeypatch, capsys):
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: (_ for _ in ()).throw(
            private_mod.PrivateError(
                "match count changed",
                code="conflict",
                details={"expectedCount": 1, "actualCount": 2},
            )
        ),
    )

    assert (
        cli.main(
            ["--json", "--private", "edit", "--if-revision", "sha256:reviewed", NOTE_UUID, "--old", "old", "--new", "new"]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out) == {
        "status": "error",
        "code": "conflict",
        "message": "match count changed",
        "details": {"expectedCount": 1, "actualCount": 2},
    }


# --- match / occurrence selector vocabulary ---------------------------------


def test_absent_match_stays_off_the_wire():
    """An omitted `match` is not sent to the helper."""
    payload = build_operations([text_operation()])
    assert payload["operations"][0]["selector"] == {
        "kind": "text",
        "text": "old",
        "scope": "body",
    }


def test_match_and_occurrence_are_forwarded_when_named():
    payload = build_operations(
        [
            text_operation(
                selector={
                    "kind": "text",
                    "text": "Photos",
                    "match": "equals",
                    "occurrence": 2,
                },
                expectedCount=2,
            )
        ]
    )
    assert payload["operations"][0]["selector"] == {
        "kind": "text",
        "text": "Photos",
        "scope": "body",
        "match": "equals",
        "occurrence": 2,
    }


def test_explicit_substring_match_is_preserved():
    payload = build_operations(
        [text_operation(selector={"kind": "text", "text": "old", "match": "substring"})]
    )
    assert payload["operations"][0]["selector"]["match"] == "substring"


def test_unknown_match_mode_is_rejected():
    with pytest.raises(ValueError, match="match must be one of"):
        build_operations(
            [text_operation(selector={"kind": "text", "text": "old", "match": "regex"})]
        )


def test_occurrence_may_not_exceed_expected_count():
    """The interaction rule: occurrence picks from the matches expectedCount vouched for."""
    with pytest.raises(ValueError, match="occurrence must not exceed"):
        build_operations(
            [
                text_operation(
                    selector={"kind": "text", "text": "old", "occurrence": 3},
                    expectedCount=2,
                )
            ]
        )


def test_occurrence_equal_to_expected_count_is_allowed():
    payload = build_operations(
        [
            text_operation(
                selector={"kind": "text", "text": "old", "occurrence": 2},
                expectedCount=2,
            )
        ]
    )
    assert payload["operations"][0]["selector"]["occurrence"] == 2
    assert payload["operations"][0]["expectedCount"] == 2


@pytest.mark.parametrize("bad", [0, -1, "2", True, 1.5])
def test_occurrence_must_be_a_positive_integer(bad):
    with pytest.raises(ValueError, match="occurrence"):
        build_operations(
            [
                text_operation(
                    selector={"kind": "text", "text": "old", "occurrence": bad},
                    expectedCount=10,
                )
            ]
        )


def test_attachment_selector_still_rejects_match_and_occurrence(tmp_path):
    attachment = tmp_path / "image.png"
    attachment.write_bytes(b"png")
    with pytest.raises(ValueError, match="unknown field"):
        build_operations(
            [
                attachment_operation(
                    str(attachment),
                    selector={
                        "kind": "attachment",
                        "identifier": "opaque-attachment-id",
                        "match": "equals",
                    },
                )
            ]
        )


def test_cli_shorthand_carries_match_and_occurrence():
    payload = editing.build_edit_payload(
        NOTE_UUID,
        old="Photos",
        new="",
        match="equals",
        occurrence=2,
        expected_count=2,
    )
    assert payload["operations"][0]["selector"] == {
        "kind": "text",
        "text": "Photos",
        "scope": "body",
        "match": "equals",
        "occurrence": 2,
    }


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"match": "equals"}, "--match is only valid"),
        ({"occurrence": 2}, "--occurrence is only valid"),
    ],
)
def test_match_and_occurrence_require_the_shorthand(kwargs, message):
    with pytest.raises(ValueError, match=message):
        editing.build_edit_payload(
            NOTE_UUID,
            operations_json=json.dumps([text_operation()]),
            **kwargs,
        )


# --- blank selector vocabulary ----------------------------------------------


def blank_operation(**overrides):
    operation = {
        "op": "replace",
        "selector": {"kind": "blank", "style": "heading"},
        "replacement": {"blocks": []},
        "expectedCount": 1,
    }
    operation.update(overrides)
    return operation


def test_a_blank_paragraph_has_no_literal_for_any_text_selector():
    """Why the blank selector exists: no match mode can reach an empty paragraph."""
    for selector in (
        {"kind": "text", "text": ""},
        {"kind": "text", "text": "", "match": "equals"},
        {"kind": "text", "text": "", "match": "equals", "occurrence": 1},
    ):
        with pytest.raises(ValueError, match="text must be a non-empty string"):
            build_operations([text_operation(selector=selector)])


def test_blank_selector_forwards_kind_and_style():
    payload = build_operations([blank_operation()])
    assert payload["operations"][0]["selector"] == {"kind": "blank", "style": "heading"}


@pytest.mark.parametrize(
    "style", ["heading", "subheading", "checklist", "bulleted", "dashed", "numbered"]
)
def test_every_addressable_blank_style_is_accepted(style):
    payload = build_operations(
        [blank_operation(selector={"kind": "blank", "style": style})]
    )
    assert payload["operations"][0]["selector"]["style"] == style


def test_blank_selector_requires_a_style():
    """There is no 'every blank block' form -- a caller must name what it means."""
    with pytest.raises(ValueError, match="style must be one of"):
        build_operations([blank_operation(selector={"kind": "blank"})])


@pytest.mark.parametrize("style", ["body", "title", "monospaced", "", None, True, 1])
def test_blank_selector_rejects_an_unaddressable_style(style):
    with pytest.raises(ValueError, match="style must be one of"):
        build_operations(
            [blank_operation(selector={"kind": "blank", "style": style})]
        )


@pytest.mark.parametrize("field", ["text", "match", "scope", "identifier"])
def test_blank_selector_rejects_text_selector_fields(field):
    with pytest.raises(ValueError, match="unknown field"):
        build_operations(
            [
                blank_operation(
                    selector={"kind": "blank", "style": "heading", field: "x"}
                )
            ]
        )


def test_blank_expected_count_is_forwarded_untouched():
    """expectedCount keeps its contract: every blank paragraph of that style."""
    payload = build_operations(
        [
            blank_operation(
                selector={"kind": "blank", "style": "checklist"}, expectedCount=5
            )
        ]
    )
    assert payload["operations"][0]["expectedCount"] == 5
    assert "occurrence" not in payload["operations"][0]["selector"]


def test_blank_occurrence_is_forwarded_when_named():
    payload = build_operations(
        [
            blank_operation(
                selector={"kind": "blank", "style": "checklist", "occurrence": 2},
                expectedCount=2,
            )
        ]
    )
    assert payload["operations"][0]["selector"] == {
        "kind": "blank",
        "style": "checklist",
        "occurrence": 2,
    }


def test_blank_occurrence_may_not_exceed_expected_count():
    """Same interaction rule as the text selector."""
    with pytest.raises(ValueError, match="occurrence must not exceed"):
        build_operations(
            [
                blank_operation(
                    selector={"kind": "blank", "style": "heading", "occurrence": 4},
                    expectedCount=3,
                )
            ]
        )


def test_blank_occurrence_equal_to_expected_count_is_allowed():
    payload = build_operations(
        [
            blank_operation(
                selector={"kind": "blank", "style": "heading", "occurrence": 3},
                expectedCount=3,
            )
        ]
    )
    assert payload["operations"][0]["selector"]["occurrence"] == 3
    assert payload["operations"][0]["expectedCount"] == 3


@pytest.mark.parametrize("bad", [0, -1, "2", True, 1.5])
def test_blank_occurrence_must_be_a_positive_integer(bad):
    with pytest.raises(ValueError, match="occurrence"):
        build_operations(
            [
                blank_operation(
                    selector={"kind": "blank", "style": "heading", "occurrence": bad},
                    expectedCount=10,
                )
            ]
        )


@pytest.mark.parametrize(
    "replacement",
    [
        {"text": ""},
        {"text": "Filled in"},
        {"runs": [{"text": "Filled in"}]},
        {"blocks": [{"type": "heading", "text": "Filled in"}]},
    ],
)
def test_blank_selector_only_deletes(replacement):
    """A paragraph picked by style alone may be removed, never written into."""
    with pytest.raises(ValueError, match="empty blocks array for a blank selector"):
        build_operations([blank_operation(replacement=replacement)])


def test_blank_selector_deletion_payload_is_exact():
    payload = editing.build_edit_payload(
        NOTE_UUID,
        operations_json=json.dumps(
            [
                blank_operation(
                    id="drop-blank-heading",
                    selector={"kind": "blank", "style": "heading", "occurrence": 2},
                    expectedCount=3,
                )
            ]
        ),
    )
    assert payload["operations"] == [
        {
            "id": "drop-blank-heading",
            "op": "replace",
            "selector": {"kind": "blank", "style": "heading", "occurrence": 2},
            "replacement": {"blocks": []},
            "expectedCount": 3,
        }
    ]


def test_unknown_selector_kind_names_every_kind():
    with pytest.raises(ValueError, match="must be 'text', 'blank', 'styled', or 'attachment'"):
        build_operations([text_operation(selector={"kind": "paragraph"})])


def test_blank_and_text_selectors_batch_together():
    payload = build_operations(
        [
            blank_operation(
                selector={"kind": "blank", "style": "checklist"}, expectedCount=2
            ),
            text_operation(selector={"kind": "text", "text": "Draft", "match": "equals"}),
        ]
    )
    kinds = [op["selector"]["kind"] for op in payload["operations"]]
    assert kinds == ["blank", "text"]


# ── insert_after: anchored inserts ───────────────────────────────────────────


def insert_operation(**overrides):
    operation = {
        "op": "insert_after",
        "selector": {"kind": "styled", "style": "subheading", "occurrence": 2},
        "replacement": {"blocks": [{"type": "body", "text": "New line"}]},
        "expectedCount": 3,
    }
    operation.update(overrides)
    return operation


def test_insert_after_styled_selector_normalizes_exactly():
    payload = build_operations([insert_operation()])
    assert payload["operations"] == [
        {
            "op": "insert_after",
            "selector": {"kind": "styled", "style": "subheading", "occurrence": 2},
            "replacement": {"blocks": [{"type": "body", "text": "New line"}]},
            "expectedCount": 3,
        }
    ]


def test_insert_after_accepts_a_whole_paragraph_text_anchor():
    payload = build_operations(
        [
            insert_operation(
                selector={"kind": "text", "text": "Screenshots", "match": "equals"},
                expectedCount=1,
            )
        ]
    )
    assert payload["operations"][0]["selector"] == {
        "kind": "text",
        "text": "Screenshots",
        "scope": "body",
        "match": "equals",
    }


def test_insert_after_accepts_a_blank_anchor_without_the_delete_only_rule():
    # A blank selector may only ever delete when it is replacing; anchoring an
    # insert to one writes nothing into it, so blocks are legal here.
    payload = build_operations(
        [
            insert_operation(
                selector={"kind": "blank", "style": "subheading"},
                expectedCount=1,
            )
        ]
    )
    assert payload["operations"][0]["replacement"] == {
        "blocks": [{"type": "body", "text": "New line"}]
    }


def test_styled_selector_cannot_replace_anything():
    with pytest.raises(ValueError, match="only valid for op 'insert_after'"):
        build_operations(
            [
                {
                    "op": "replace",
                    "selector": {"kind": "styled", "style": "heading"},
                    "replacement": {"blocks": []},
                    "expectedCount": 1,
                }
            ]
        )


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        (
            insert_operation(replacement={"text": "plain"}),
            "must be a non-empty blocks array for insert_after",
        ),
        (
            insert_operation(replacement={"blocks": []}),
            "must be a non-empty blocks array for insert_after",
        ),
        (
            insert_operation(replacement={"blocks": [{"type": "title", "text": "New"}]}),
            "cannot introduce a title block",
        ),
        (
            insert_operation(
                selector={"kind": "attachment", "identifier": "att-1"}, expectedCount=1
            ),
            "cannot anchor an insert_after",
        ),
        (
            insert_operation(selector={"kind": "styled", "style": "body"}),
            "style must be one of",
        ),
        (
            insert_operation(selector={"kind": "styled", "style": "heading", "text": "x"}),
            r"unknown field\(s\): text",
        ),
        (
            insert_operation(
                selector={"kind": "styled", "style": "heading", "occurrence": 4},
                expectedCount=3,
            ),
            "occurrence must not exceed",
        ),
    ],
)
def test_insert_after_rejects_incompatible_operations(operation, message):
    with pytest.raises(ValueError, match=message):
        build_operations([operation])


def test_insert_shorthand_builds_a_styled_anchor():
    payload = editing.build_edit_payload(
        NOTE_UUID,
        insert_after_style="subheading",
        blocks_json=json.dumps([{"type": "body", "text": "Added"}]),
        occurrence=2,
        expected_count=3,
    )
    assert payload["operations"] == [
        {
            "op": "insert_after",
            "selector": {"kind": "styled", "style": "subheading", "occurrence": 2},
            "replacement": {"blocks": [{"type": "body", "text": "Added"}]},
            "expectedCount": 3,
        }
    ]


def test_insert_shorthand_text_anchor_always_matches_a_whole_paragraph():
    payload = editing.build_edit_payload(
        NOTE_UUID,
        insert_after="Screenshots",
        blocks_json=json.dumps([{"type": "checklist", "items": ["Shoot it"], "checked": [False]}]),
    )
    operation = payload["operations"][0]
    assert operation["selector"] == {
        "kind": "text",
        "text": "Screenshots",
        "scope": "body",
        "match": "equals",
    }
    assert operation["expectedCount"] == 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        (
            {"insert_after": "A", "insert_after_style": "heading", "blocks_json": "[]"},
            "exactly one anchor",
        ),
        ({"insert_after": "A"}, "requires --blocks"),
        (
            {"insert_after": "A", "blocks_json": json.dumps([])},
            "non-empty JSON array",
        ),
        (
            {"insert_after_style": "heading", "blocks_json": "[]", "scope": "body"},
            "only valid with a text anchor",
        ),
        (
            {"insert_after": "A", "blocks_json": "[]", "match": "substring"},
            "not valid for an insert",
        ),
        (
            {"insert_after": "A", "blocks_json": "[]", "old": "x", "new": "y"},
            "exactly one operation source",
        ),
    ],
)
def test_insert_shorthand_rejects_incoherent_input(kwargs, message):
    with pytest.raises(ValueError, match=message):
        editing.build_edit_payload(NOTE_UUID, **kwargs)


def test_insert_after_cli_sends_the_styled_payload(monkeypatch, capsys):
    captured: dict = {}

    def fake_private_call_result(payload, **_kwargs):
        captured["payload"] = payload
        return private_mod.PrivateResult(status="ok", data={"changed": True})

    monkeypatch.setattr(private_mod, "require_private", lambda *_a, **_k: None)
    monkeypatch.setattr(cli.private_mod, "private_call_result", fake_private_call_result)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)

    assert cli.main(
        [
            "--private",
            "--json",
            "edit", "--if-revision", "sha256:reviewed",
            NOTE_UUID,
            "--insert-after-style",
            "subheading",
            "--occurrence",
            "2",
            "--expected-count",
            "3",
            "--blocks",
            json.dumps([{"type": "body", "text": "Added"}]),
        ]
    ) == 0
    capsys.readouterr()
    assert captured["payload"]["action"] == "edit_note"
    assert captured["payload"]["operations"] == [
        {
            "op": "insert_after",
            "selector": {"kind": "styled", "style": "subheading", "occurrence": 2},
            "replacement": {"blocks": [{"type": "body", "text": "Added"}]},
            "expectedCount": 3,
        }
    ]


def test_insert_after_cli_reads_blocks_from_a_file(monkeypatch, tmp_path, capsys):
    captured: dict = {}

    def fake_private_call_result(payload, **_kwargs):
        captured["payload"] = payload
        return private_mod.PrivateResult(status="ok", data={"changed": True})

    blocks_file = tmp_path / "blocks.json"
    blocks_file.write_text(json.dumps([{"type": "body", "text": "From file"}]), encoding="utf-8")
    monkeypatch.setattr(private_mod, "require_private", lambda *_a, **_k: None)
    monkeypatch.setattr(cli.private_mod, "private_call_result", fake_private_call_result)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)

    assert cli.main(
        [
            "--private",
            "--json",
            "edit", "--if-revision", "sha256:reviewed",
            NOTE_UUID,
            "--insert-after",
            "Screenshots",
            "--blocks-file",
            str(blocks_file),
        ]
    ) == 0
    capsys.readouterr()
    operation = captured["payload"]["operations"][0]
    assert operation["op"] == "insert_after"
    assert operation["replacement"] == {"blocks": [{"type": "body", "text": "From file"}]}
