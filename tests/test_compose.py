import json

import pytest

from notesctl import cli
from notesctl import compose as compose_mod
from notesctl import private as private_mod


# --------------------------------------------------------------------------
# parse_compose_input — pure parsing / precedence
# --------------------------------------------------------------------------

def parse(doc=None, blocks=None, stdin=None, **flags):
    return compose_mod.parse_compose_input(
        doc_json=doc, blocks_json=blocks, stdin_text=stdin, flags=flags
    )


def test_full_doc_create():
    doc = json.dumps(
        {
            "mode": "create",
            "title": "Weekly Review",
            "folder": "Work",
            "blocks": [
                {"type": "heading", "text": "Highlights"},
                {"type": "body", "text": "Shipped compose."},
                {"type": "divider"},
            ],
        }
    )
    payload = parse(doc=doc)
    assert payload == {
        "action": "compose_note",
        "mode": "create",
        "title": "Weekly Review",
        "folder": "Work",
        "blocks": [
            {"type": "heading", "text": "Highlights"},
            {"type": "body", "text": "Shipped compose."},
            {"type": "divider"},
        ],
    }


def test_blocks_only_append_requires_id_via_flag():
    blocks = json.dumps([{"type": "body", "text": "one more"}])
    payload = parse(blocks=blocks, mode="append", id="UUID-1")
    assert payload == {
        "action": "compose_note",
        "mode": "append",
        "identifier": "UUID-1",
        "blocks": [{"type": "body", "text": "one more"}],
    }


def test_append_guard_fields_are_normalized_from_flags_and_document():
    blocks = [{"type": "body", "text": "one more"}]
    from_flags = parse(
        blocks=json.dumps(blocks),
        mode="append",
        id="UUID-1",
        dryRun=True,
    )
    from_document = parse(
        doc=json.dumps(
            {
                "mode": "append",
                "identifier": "UUID-1",
                "blocks": blocks,
                "ifRevision": "sha256:before",
            }
        )
    )

    assert from_flags["dryRun"] is True
    assert from_document["ifRevision"] == "sha256:before"


def test_compose_normalizes_direct_note_and_full_destination_scope_guards():
    folder = "00000000-0000-0000-0000-000000000002"
    direct = parse(
        blocks=json.dumps([{"type": "body", "text": "one more"}]),
        mode="append",
        id="UUID-1",
        ifFolderIdentifier=folder,
    )
    scope_guard = {
        "notes": [],
        "folders": [folder],
        "forbiddenFolderIdentifiers": [],
    }
    create = parse(
        doc=json.dumps(
            {
                "mode": "create",
                "title": "Scoped create",
                "folder": folder,
                "scopeGuard": scope_guard,
                "blocks": [{"type": "body", "text": "body"}],
            }
        )
    )

    assert direct["ifFolderIdentifier"] == folder
    assert create["scopeGuard"] == scope_guard


def test_compose_rejects_both_scope_guard_forms():
    with pytest.raises(ValueError, match="scopeGuard or ifFolderIdentifier"):
        parse(
            blocks=json.dumps([{"type": "body", "text": "one more"}]),
            mode="append",
            id="UUID-1",
            ifFolderIdentifier="00000000-0000-0000-0000-000000000002",
            scopeGuard={"notes": [], "folders": []},
        )


def test_attachment_preserving_append_normalizes_both_guard_tokens():
    blocks = [{"type": "heading", "text": "Next steps"}]
    plan = parse(
        blocks=json.dumps(blocks),
        mode="append",
        id="UUID-1",
        dryRun=True,
        preserveAttachments=True,
    )
    apply = parse(
        blocks=json.dumps(blocks),
        mode="append",
        id="UUID-1",
        ifRevision="sha256:body",
        ifAttachmentSnapshotDigest="sha256:attachments",
        preserveAttachments=True,
    )

    assert plan["preserveAttachments"] is True
    assert plan["dryRun"] is True
    assert apply["preserveAttachments"] is True
    assert apply["ifRevision"] == "sha256:body"
    assert apply["ifAttachmentSnapshotDigest"] == "sha256:attachments"


def test_attachment_preserving_append_normalizes_exact_insert_before_heading():
    selector = {
        "kind": "text",
        "text": "Summary",
        "scope": "body",
        "match": "equals",
        "occurrence": 1,
        "expectedCount": 1,
        "expectedStyle": "heading",
    }
    payload = parse(
        blocks=json.dumps([{"type": "heading", "text": "Next steps"}]),
        mode="append",
        id="UUID-1",
        dryRun=True,
        preserveAttachments=True,
        insertBefore=selector,
    )

    assert payload["insertBefore"] == selector


@pytest.mark.parametrize(
    ("selector", "message"),
    [
        ({"text": "Summary"}, "insertBefore.kind"),
        (
            {
                "kind": "text",
                "text": "Summary",
                "scope": "body",
                "match": "equals",
                "occurrence": 1,
                "expectedCount": 1,
                "expectedStyle": "subheading",
            },
            "insertBefore.expectedStyle",
        ),
    ],
)
def test_attachment_preserving_insert_before_is_narrow_and_explicit(selector, message):
    with pytest.raises(ValueError, match=message):
        parse(
            blocks=json.dumps([{"type": "heading", "text": "Next steps"}]),
            mode="append",
            id="UUID-1",
            dryRun=True,
            preserveAttachments=True,
            insertBefore=selector,
        )


def test_insert_before_is_unavailable_to_ordinary_or_prepend_compose():
    selector = {
        "kind": "text",
        "text": "Summary",
        "scope": "body",
        "match": "equals",
        "occurrence": 1,
        "expectedCount": 1,
        "expectedStyle": "heading",
    }
    with pytest.raises(ValueError, match="requires preserveAttachments"):
        parse(
            blocks=json.dumps([{"type": "heading", "text": "Next steps"}]),
            mode="append",
            id="UUID-1",
            dryRun=True,
            insertBefore=selector,
        )
    with pytest.raises(ValueError, match="valid only.*append"):
        parse(
            blocks=json.dumps([{"type": "heading", "text": "Next steps"}]),
            mode="prepend",
            id="UUID-1",
            dryRun=True,
            preserveAttachments=True,
            insertBefore=selector,
        )


@pytest.mark.parametrize(
    "blocks",
    [
        [{"type": "divider"}],
        [{"type": "attachment", "file": "/tmp/payload"}],
        [{"type": "table", "rows": [["A"]]}],
        [{"type": "link", "url": "https://example.com"}],
    ],
)
def test_attachment_preserving_append_rejects_incoming_attachment_blocks(blocks):
    with pytest.raises(ValueError, match="attachment-preserving compose"):
        parse(
            blocks=json.dumps(blocks),
            mode="append",
            id="UUID-1",
            dryRun=True,
            preserveAttachments=True,
        )


def test_attachment_preserving_append_requires_the_complete_apply_guard():
    with pytest.raises(ValueError, match="requires both ifRevision"):
        parse(
            blocks=json.dumps([{"type": "body", "text": "x"}]),
            mode="append",
            id="UUID-1",
            ifRevision="sha256:body",
            preserveAttachments=True,
        )

    with pytest.raises(ValueError, match="requires preserveAttachments"):
        parse(
            blocks=json.dumps([{"type": "body", "text": "x"}]),
            mode="append",
            id="UUID-1",
            ifRevision="sha256:body",
            ifAttachmentSnapshotDigest="sha256:attachments",
        )


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"dryRun": "true"}, "dryRun must be a boolean"),
        ({"ifRevision": ""}, "ifRevision must be a non-empty string"),
        (
            {"ifAttachmentSnapshotDigest": ""},
            "ifAttachmentSnapshotDigest must be a non-empty string",
        ),
        (
            {"preserveAttachments": "true"},
            "preserveAttachments must be a boolean",
        ),
        (
            {"requireNonSystemPaper": "true"},
            "requireNonSystemPaper must be a boolean",
        ),
    ],
)
def test_compose_rejects_malformed_guard_fields(extra, message):
    with pytest.raises(ValueError, match=message):
        parse(
            doc=json.dumps(
                {
                    "mode": "append",
                    "identifier": "UUID-1",
                    "blocks": [{"type": "body", "text": "x"}],
                    **extra,
                }
            )
        )


def test_compose_document_rejects_unknown_top_level_fields():
    with pytest.raises(ValueError, match=r"unknown field\(s\): surprise"):
        parse(
            doc=json.dumps(
                {
                    "mode": "create",
                    "title": "New",
                    "blocks": [{"type": "body", "text": "x"}],
                    "surprise": True,
                }
            )
        )


def test_compose_document_rejects_both_identifier_aliases():
    with pytest.raises(ValueError, match="exactly one of 'identifier' or 'id'"):
        parse(
            doc=json.dumps(
                {
                    "mode": "append",
                    "identifier": "UUID-1",
                    "id": "UUID-2",
                    "blocks": [{"type": "body", "text": "x"}],
                }
            )
        )


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("mode", "mode must be one of"),
        ("title", "title must be a non-empty string"),
        ("folder", "folder must be a non-empty string"),
        ("account", "account must be a non-empty string"),
        ("identifier", "identifier must be a non-empty string"),
        ("id", "id must be a non-empty string"),
        ("blocks", "'blocks' must be a JSON array"),
        ("dryRun", "dryRun must be a boolean"),
        ("ifRevision", "ifRevision must be a non-empty string"),
        (
            "ifAttachmentSnapshotDigest",
            "ifAttachmentSnapshotDigest must be a non-empty string",
        ),
        ("preserveAttachments", "preserveAttachments must be a boolean"),
        (
            "requireNonSystemPaper",
            "requireNonSystemPaper must be a boolean",
        ),
    ],
)
def test_compose_document_rejects_explicit_null_typed_fields(field, message):
    document = {
        "mode": "append",
        "identifier": "UUID-1",
        "blocks": [{"type": "body", "text": "x"}],
        field: None,
    }
    if field == "id":
        document.pop("identifier")

    with pytest.raises(ValueError, match=message):
        parse(doc=json.dumps(document))


@pytest.mark.parametrize(
    ("field", "flag"),
    [
        ("mode", {"mode": "append"}),
        ("ifRevision", {"ifRevision": "sha256:flag"}),
    ],
)
def test_compose_document_null_is_invalid_even_when_flag_would_override(
    field,
    flag,
):
    document = {
        "mode": "append",
        "identifier": "UUID-1",
        "blocks": [{"type": "body", "text": "x"}],
        field: None,
    }

    with pytest.raises(ValueError):
        parse(doc=json.dumps(document), **flag)


@pytest.mark.parametrize(
    "guard",
    [
        {"dryRun": True},
        {"dryRun": False},
        {"ifRevision": "sha256:r"},
        {"ifAttachmentSnapshotDigest": "sha256:a"},
        {"preserveAttachments": True},
        {"preserveAttachments": False},
        {"requireNonSystemPaper": True},
        {"requireNonSystemPaper": False},
    ],
)
def test_create_rejects_revision_guards(guard):
    with pytest.raises(ValueError, match="create does not support"):
        parse(
            doc=json.dumps(
                {
                    "mode": "create",
                    "title": "New",
                    "blocks": [{"type": "body", "text": "x"}],
                    **guard,
                }
            )
        )


def test_stdin_doc_prepend():
    doc = json.dumps(
        {"mode": "prepend", "identifier": "UUID-2", "blocks": [{"type": "body", "text": "top"}]}
    )
    payload = parse(stdin=doc)
    assert payload["mode"] == "prepend"
    assert payload["identifier"] == "UUID-2"
    assert payload["blocks"] == [{"type": "body", "text": "top"}]


def test_bare_blocks_array_document():
    doc = json.dumps([{"type": "body", "text": "hi"}])
    payload = parse(doc=doc, title="T")
    assert payload["mode"] == "create"
    assert payload["title"] == "T"
    assert payload["blocks"] == [{"type": "body", "text": "hi"}]


def test_flag_precedence_over_doc():
    doc = json.dumps(
        {
            "mode": "create",
            "title": "Doc Title",
            "folder": "DocFolder",
            "account": "DocAccount",
            "blocks": [{"type": "body", "text": "x"}],
        }
    )
    payload = parse(doc=doc, title="Flag Title", folder="FlagFolder", account="FlagAccount")
    assert payload["title"] == "Flag Title"
    assert payload["folder"] == "FlagFolder"
    assert payload["account"] == "FlagAccount"


def test_blocks_flag_overrides_doc_blocks():
    doc = json.dumps({"title": "T", "blocks": [{"type": "body", "text": "docblock"}]})
    blocks = json.dumps([{"type": "body", "text": "flagblock"}])
    payload = parse(doc=doc, blocks=blocks)
    assert payload["blocks"] == [{"type": "body", "text": "flagblock"}]


def test_mode_defaults_to_create():
    payload = parse(blocks=json.dumps([{"type": "title", "text": "New"}]))
    assert payload["mode"] == "create"


# --------------------------------------------------------------------------
# Block normalization — every type + shorthands
# --------------------------------------------------------------------------

def test_paragraph_alias_normalizes_to_body():
    payload = parse(blocks=json.dumps([{"type": "paragraph", "text": "p"}]), title="T")
    assert payload["blocks"] == [{"type": "body", "text": "p"}]


def test_monospaced_alias_normalizes_to_code():
    payload = parse(blocks=json.dumps([{"type": "monospaced", "text": "x=1"}]), title="T")
    assert payload["blocks"] == [{"type": "code", "text": "x=1"}]


def test_all_text_block_types():
    blocks = json.dumps(
        [
            {"type": "title", "text": "A"},
            {"type": "heading", "text": "B"},
            {"type": "subheading", "text": "C"},
            {"type": "body", "text": "D"},
            {"type": "quote", "text": "E"},
            {"type": "code", "text": "F"},
        ]
    )
    payload = parse(blocks=blocks)
    assert [b["type"] for b in payload["blocks"]] == [
        "title", "heading", "subheading", "body", "quote", "code"
    ]
    assert all("text" in b for b in payload["blocks"])


def test_bare_string_block_becomes_body():
    payload = parse(blocks=json.dumps(["just text"]), title="T")
    assert payload["blocks"] == [{"type": "body", "text": "just text"}]


def test_list_blocks_string_items():
    for kind in ("bulleted", "dashed", "numbered"):
        payload = parse(blocks=json.dumps([{"type": kind, "items": ["one", "two"]}]), title="T")
        assert payload["blocks"] == [
            {"type": kind, "items": [{"text": "one"}, {"text": "two"}]}
        ]


def test_list_block_bare_text_shorthand():
    payload = parse(blocks=json.dumps([{"type": "bulleted", "text": "solo"}]), title="T")
    assert payload["blocks"] == [{"type": "bulleted", "items": [{"text": "solo"}]}]


def test_checklist_items_with_parallel_checked():
    blocks = json.dumps(
        [{"type": "checklist", "items": ["Draft", "Publish"], "checked": [True, False]}]
    )
    payload = parse(blocks=blocks, title="T")
    assert payload["blocks"] == [
        {
            "type": "checklist",
            "items": [
                {"text": "Draft", "checked": True},
                {"text": "Publish", "checked": False},
            ],
        }
    ]


def test_lists_take_a_start_levels_and_raised_text():
    items = [{"text": "four"}, {"text": "deep", "indent": 1}, {"runs": [{"text": "2", "superscript": 1}]}]
    request = parse(blocks=json.dumps([{"type": "numbered", "start": 4, "items": items}]), title="T")
    assert request["blocks"][0]["start"] == 4
    assert request["blocks"][0]["items"][1]["indent"] == 1


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"type": "numbered", "start": 0, "items": ["a"]}, "'start' must be a whole number"),
        ({"type": "numbered", "start": True, "items": ["a"]}, "'start' must be a whole number"),
        ({"type": "bulleted", "start": 2, "items": ["a"]}, "only a numbered list takes 'start'"),
        ({"type": "bulleted", "items": [{"text": "a", "indent": 17}]}, "'indent' must be a whole number"),
        ({"type": "body", "runs": [{"text": "a", "superscript": 2}]}, "superscript must be 1"),
    ],
)
def test_list_start_levels_and_raised_text_are_checked(block, message):
    with pytest.raises(ValueError, match=message):
        parse(blocks=json.dumps([block]), title="T")


def test_checklist_object_items_default_unchecked():
    blocks = json.dumps(
        [{"type": "checklist", "items": [{"text": "a", "checked": True}, {"text": "b"}]}]
    )
    payload = parse(blocks=blocks, title="T")
    assert payload["blocks"][0]["items"] == [
        {"text": "a", "checked": True},
        {"text": "b", "checked": False},
    ]


def test_divider_block():
    payload = parse(blocks=json.dumps([{"type": "divider"}]), title="T")
    assert payload["blocks"] == [{"type": "divider"}]


def test_link_block():
    payload = parse(blocks=json.dumps([{"type": "link", "url": "https://x.com"}]), title="T")
    assert payload["blocks"] == [{"type": "link", "url": "https://x.com"}]


NOTE_UUID = "8f0c1a2b-1111-4222-8333-444455556666"


def test_note_link_run_is_a_chip_with_no_text_of_its_own():
    payload = parse(
        blocks=json.dumps(
            [
                {"type": "body", "runs": ["See ", {"noteLink": NOTE_UUID}, "."]},
                {"type": "bulleted", "items": [{"text": "", "runs": [{"noteLink": NOTE_UUID}]}]},
            ]
        ),
        title="T",
    )
    chip = {"text": "", "noteLink": NOTE_UUID.upper()}
    assert payload["blocks"][0]["runs"] == [{"text": "See "}, chip, {"text": "."}]
    assert payload["blocks"][1]["items"] == [{"text": "", "runs": [chip]}]


@pytest.mark.parametrize(
    ("run", "message"),
    [
        ({"noteLink": "not-a-uuid"}, "noteLink must be a note UUID"),
        ({"noteLink": NOTE_UUID, "text": "Plan"}, "takes no other fields"),
        ({"noteLink": NOTE_UUID, "bold": True}, "takes no other fields"),
    ],
)
def test_note_link_run_rejects_a_bad_target_or_extra_fields(run, message):
    with pytest.raises(ValueError, match=message):
        parse(blocks=json.dumps([{"type": "body", "runs": [run]}]), title="T")


def test_note_link_run_is_refused_where_no_chip_can_be_made():
    # An attachment-preserving write must not add an attachment.
    with pytest.raises(ValueError, match="does not accept noteLink runs"):
        parse(
            blocks=json.dumps([{"type": "body", "runs": [{"noteLink": NOTE_UUID}]}]),
            mode="append",
            id="UUID-1",
            dryRun=True,
            preserveAttachments=True,
        )
    # The paragraph editors reuse the run normalizer and create no attachments.
    with pytest.raises(ValueError, match="work only in compose"):
        compose_mod.normalize_run({"noteLink": NOTE_UUID})


def test_link_block_preserves_mode_and_text():
    payload = parse(
        blocks=json.dumps(
            [{"type": "link", "url": "https://x.com", "linkMode": "hyperlink", "text": "Click"}]
        ),
        title="T",
    )
    assert payload["blocks"] == [
        {"type": "link", "url": "https://x.com", "linkMode": "hyperlink", "text": "Click"}
    ]


def test_link_block_raw_mode_alias():
    payload = parse(blocks=json.dumps([{"type": "link", "url": "https://x.com", "mode": "raw"}]), title="T")
    assert payload["blocks"] == [{"type": "link", "url": "https://x.com", "linkMode": "raw"}]


def test_link_block_rejects_bad_mode():
    with pytest.raises(ValueError, match="linkMode"):
        parse(blocks=json.dumps([{"type": "link", "url": "https://x.com", "linkMode": "bogus"}]), title="T")


@pytest.mark.parametrize("text", [None, ""])
def test_hyperlink_block_requires_nonempty_text(text):
    block = {"type": "link", "url": "https://x.com", "linkMode": "hyperlink"}
    if text is not None:
        block["text"] = text
    with pytest.raises(ValueError, match="requires non-empty 'text'"):
        parse(blocks=json.dumps([block]), title="T")


def test_attachment_path_is_expanded_absolute():
    blocks = json.dumps([{"type": "attachment", "file": "~/Desktop/chart.png", "filename": "c.png"}])
    payload = parse(blocks=blocks, title="T")
    block = payload["blocks"][0]
    assert block["type"] == "attachment"
    assert block["filename"] == "c.png"
    assert block["file"].startswith("/")
    assert "~" not in block["file"]
    assert block["file"].endswith("/Desktop/chart.png")


def test_attachment_pasteboard():
    payload = parse(blocks=json.dumps([{"type": "attachment", "pasteboard": True}]), title="T")
    assert payload["blocks"] == [{"type": "attachment", "pasteboard": True}]


def test_table_block():
    blocks = json.dumps([{"type": "table", "rows": [["Feature", "Status"], ["compose", "done"]]}])
    payload = parse(blocks=blocks, title="T")
    assert payload["blocks"] == [
        {"type": "table", "rows": [["Feature", "Status"], ["compose", "done"]]}
    ]


def test_table_cells_are_stringified():
    blocks = json.dumps([{"type": "table", "rows": [[1, None], [True, "x"]]}])
    payload = parse(blocks=blocks, title="T")
    assert payload["blocks"][0]["rows"] == [["1", ""], ["True", "x"]]


def test_runs_normalize_flags_and_highlight_and_color():
    blocks = json.dumps(
        [
            {
                "type": "body",
                "runs": [
                    {"text": "bold", "bold": True},
                    {"text": "hl", "highlight": "Mint"},
                    {"text": "col", "color": "#AABBCC"},
                    {"text": "link", "link": "https://x.com", "italic": True},
                ],
            }
        ]
    )
    payload = parse(blocks=blocks, title="T")
    runs = payload["blocks"][0]["runs"]
    assert runs[0] == {"text": "bold", "bold": True}
    assert runs[1] == {"text": "hl", "highlight": "Mint"}
    assert runs[2] == {"text": "col", "color": "#AABBCC"}
    assert runs[3] == {"text": "link", "italic": True, "link": "https://x.com"}


def test_list_item_text_and_runs_remains_supported():
    payload = parse(
        blocks=json.dumps(
            [
                {
                    "type": "bulleted",
                    "items": [
                        {
                            "text": "Styled",
                            "runs": [{"text": "Styled", "bold": True}],
                        }
                    ],
                }
            ]
        ),
        title="T",
    )
    assert payload["blocks"][0]["items"] == [
        {"text": "Styled", "runs": [{"text": "Styled", "bold": True}]}
    ]


@pytest.mark.parametrize("kind", ["bulleted", "checklist"])
def test_a_list_item_may_give_runs_without_text(kind):
    target = "8F86E32C-E326-4C6D-9E5F-C98A031DFCAE"
    block = {"type": kind, "items": [{"runs": ["See ", {"text": "this", "bold": True}, {"noteLink": target}]}]}
    [item] = compose_mod.normalize_blocks([block])[0]["items"]
    assert item["text"] == "See this"
    assert item["runs"] == [{"text": "See "}, {"text": "this", "bold": True}, {"text": "", "noteLink": target}]


def test_compose_text_blocks_keep_multiline_content():
    payload = parse(
        blocks=json.dumps([{"type": "body", "text": "First\nSecond"}]),
        title="T",
    )
    assert payload["blocks"] == [{"type": "body", "text": "First\nSecond"}]


# --------------------------------------------------------------------------
# Validation errors
# --------------------------------------------------------------------------

def test_error_no_input():
    with pytest.raises(ValueError, match="compose needs blocks"):
        parse()


def test_error_invalid_json():
    with pytest.raises(ValueError, match="not valid JSON"):
        parse(doc="{not json")


def test_error_unknown_block_type():
    with pytest.raises(ValueError, match="unknown block type"):
        parse(blocks=json.dumps([{"type": "widget"}]), title="T")


def test_error_link_without_url():
    with pytest.raises(ValueError, match="link.*url"):
        parse(blocks=json.dumps([{"type": "link"}]), title="T")


def test_error_attachment_without_source():
    with pytest.raises(ValueError, match="attachment.*file.*pasteboard"):
        parse(blocks=json.dumps([{"type": "attachment"}]), title="T")


def test_error_table_rows_not_list_of_lists():
    with pytest.raises(ValueError, match="table.*list of lists"):
        parse(blocks=json.dumps([{"type": "table", "rows": ["a", "b"]}]), title="T")


def test_error_create_without_title_source():
    with pytest.raises(ValueError, match="create requires a title"):
        parse(blocks=json.dumps([{"type": "body", "text": "x"}]))


def test_error_append_without_id():
    with pytest.raises(ValueError, match="append requires --id"):
        parse(blocks=json.dumps([{"type": "body", "text": "x"}]), mode="append")


def test_error_prepend_without_id():
    with pytest.raises(ValueError, match="prepend requires --id"):
        parse(blocks=json.dumps([{"type": "body", "text": "x"}]), mode="prepend")


@pytest.mark.parametrize("source", ["flag", "document"])
def test_error_create_rejects_target_identifier(source):
    blocks = [{"type": "body", "text": "x"}]
    with pytest.raises(ValueError, match="create does not accept an identifier"):
        if source == "flag":
            parse(blocks=json.dumps(blocks), mode="create", title="T", id="UUID-1")
        else:
            parse(
                doc=json.dumps(
                    {
                        "mode": "create",
                        "title": "T",
                        "identifier": "UUID-1",
                        "blocks": blocks,
                    }
                )
            )


@pytest.mark.parametrize("mode", ["append", "prepend"])
@pytest.mark.parametrize("source", ["flag", "document"])
def test_error_existing_note_modes_reject_create_only_fields(mode, source):
    blocks = [{"type": "body", "text": "x"}]
    with pytest.raises(ValueError, match=f"{mode} does not accept create-only fields"):
        if source == "flag":
            parse(
                blocks=json.dumps(blocks),
                mode=mode,
                id="UUID-1",
                title="Ignored",
                folder="Ignored",
                account="Ignored",
            )
        else:
            parse(
                doc=json.dumps(
                    {
                        "mode": mode,
                        "identifier": "UUID-1",
                        "title": "Ignored",
                        "folder": "Ignored",
                        "account": "Ignored",
                        "blocks": blocks,
                    }
                )
            )


def test_error_bad_mode():
    with pytest.raises(ValueError, match="mode must be one of"):
        parse(blocks=json.dumps([{"type": "body", "text": "x"}]), mode="replace")


@pytest.mark.parametrize("mode", ["", False])
def test_error_explicit_empty_or_non_string_mode_does_not_default_to_create(mode):
    document = json.dumps(
        {
            "mode": mode,
            "title": "Must not be created",
            "blocks": [{"type": "body", "text": "x"}],
        }
    )
    with pytest.raises(ValueError, match="mode must be one of"):
        parse(doc=document)


def test_error_compose_requires_at_least_one_block():
    with pytest.raises(ValueError, match="at least one block"):
        parse(blocks="[]", title="Title only")


@pytest.mark.parametrize("mode", ["append", "prepend"])
def test_error_existing_note_modes_reject_title_blocks(mode):
    with pytest.raises(ValueError, match=f"{mode} does not accept a title block"):
        parse(
            blocks=json.dumps([{"type": "title", "text": "Wrong"}]),
            mode=mode,
            id="UUID-1",
        )


@pytest.mark.parametrize("flag", ["bold", "italic", "underline", "strikethrough"])
@pytest.mark.parametrize("value", [1, "true", [], {}])
def test_error_run_format_flags_require_real_booleans(flag, value):
    with pytest.raises(ValueError, match=f"run '{flag}' must be a boolean"):
        parse(
            blocks=json.dumps(
                [{"type": "body", "runs": [{"text": "x", flag: value}]}]
            ),
            title="T",
        )


def test_error_bad_highlight():
    with pytest.raises(ValueError, match="highlight.*invalid"):
        parse(
            blocks=json.dumps([{"type": "body", "runs": [{"text": "x", "highlight": "Teal"}]}]),
            title="T",
        )


def test_error_bad_color():
    with pytest.raises(ValueError, match="color.*#RRGGBB"):
        parse(
            blocks=json.dumps([{"type": "body", "runs": [{"text": "x", "color": "red"}]}]),
            title="T",
        )


def test_error_text_block_without_text():
    with pytest.raises(ValueError, match="requires exactly one of 'text' or 'runs'"):
        parse(blocks=json.dumps([{"type": "heading"}]), title="T")


def test_error_text_block_rejects_text_and_runs_together():
    block = {"type": "body", "text": "plain", "runs": [{"text": "rich"}]}
    with pytest.raises(ValueError, match="exactly one of 'text' or 'runs'"):
        parse(blocks=json.dumps([block]), title="T")


@pytest.mark.parametrize("runs", [[], [{"text": ""}]])
def test_error_text_block_runs_must_contain_text(runs):
    with pytest.raises(ValueError, match="runs.*(?:non-empty|contain text)"):
        parse(blocks=json.dumps([{"type": "body", "runs": runs}]), title="T")


@pytest.mark.parametrize("kind", ["bulleted", "dashed", "numbered", "checklist"])
def test_error_list_blocks_reject_items_and_text_together(kind):
    block = {"type": kind, "items": ["one"], "text": "two"}
    with pytest.raises(ValueError, match="exactly one of 'items' or 'text'"):
        parse(blocks=json.dumps([block]), title="T")


@pytest.mark.parametrize("kind", ["bulleted", "dashed", "numbered", "checklist"])
def test_error_list_blocks_require_nonempty_items(kind):
    with pytest.raises(ValueError, match="items.*non-empty"):
        parse(blocks=json.dumps([{"type": kind, "items": []}]), title="T")


@pytest.mark.parametrize("kind", ["bulleted", "dashed", "numbered", "checklist"])
def test_error_list_blocks_reject_block_level_runs(kind):
    block = {"type": kind, "text": "one", "runs": [{"text": "one", "bold": True}]}
    with pytest.raises(ValueError, match="rich list content belongs in an item 'runs'"):
        parse(blocks=json.dumps([block]), title="T")


@pytest.mark.parametrize(
    ("checked", "message"),
    [
        ([True], "match items length"),
        ([True, 0], "only booleans"),
    ],
)
def test_error_checklist_parallel_checked_is_exact_and_boolean(checked, message):
    block = {"type": "checklist", "items": ["one", "two"], "checked": checked}
    with pytest.raises(ValueError, match=message):
        parse(blocks=json.dumps([block]), title="T")


def test_error_checklist_rejects_two_checked_sources():
    block = {
        "type": "checklist",
        "items": [{"text": "one", "checked": True}],
        "checked": [False],
    }
    with pytest.raises(ValueError, match="either top-level 'checked' or per-item"):
        parse(blocks=json.dumps([block]), title="T")


def test_error_checklist_per_item_checked_must_be_boolean():
    block = {"type": "checklist", "items": [{"text": "one", "checked": 1}]}
    with pytest.raises(ValueError, match="item 0 'checked' must be a boolean"):
        parse(blocks=json.dumps([block]), title="T")


def test_error_list_item_runs_must_be_nonempty():
    block = {"type": "bulleted", "items": [{"text": "one", "runs": []}]}
    with pytest.raises(ValueError, match="list item.*runs.*non-empty"):
        parse(blocks=json.dumps([block]), title="T")


def test_error_attachment_rejects_file_and_pasteboard_together():
    block = {"type": "attachment", "file": "/tmp/file", "pasteboard": True}
    with pytest.raises(ValueError, match="exactly one"):
        parse(blocks=json.dumps([block]), title="T")


def test_error_link_rejects_conflicting_mode_aliases():
    block = {
        "type": "link",
        "url": "https://example.com",
        "linkMode": "raw",
        "mode": "rich",
    }
    with pytest.raises(ValueError, match="cannot disagree"):
        parse(blocks=json.dumps([block]), title="T")


def test_error_blocks_not_array():
    with pytest.raises(ValueError, match="must be a JSON array"):
        parse(blocks=json.dumps({"type": "body", "text": "x"}))


def test_title_from_leading_title_block_satisfies_create():
    payload = parse(blocks=json.dumps([{"type": "title", "text": "Hello"}]))
    assert payload["mode"] == "create"
    assert "title" not in payload


@pytest.mark.parametrize("source", ["flag", "document"])
def test_error_create_rejects_top_level_title_plus_title_block(source):
    blocks = [{"type": "title", "text": "Block title"}]
    with pytest.raises(ValueError, match="exactly one title source"):
        if source == "flag":
            parse(blocks=json.dumps(blocks), title="Top-level title")
        else:
            parse(doc=json.dumps({"title": "Top-level title", "blocks": blocks}))


@pytest.mark.parametrize(
    ("blocks", "message"),
    [
        (
            [
                {"type": "body", "text": "Body"},
                {"type": "title", "text": "Late"},
            ],
            "must be the first block",
        ),
        (
            [
                {"type": "title", "text": "One"},
                {"type": "title", "text": "Two"},
            ],
            "at most one title block",
        ),
    ],
)
def test_error_title_block_must_be_unique_and_first(blocks, message):
    with pytest.raises(ValueError, match=message):
        parse(blocks=json.dumps(blocks))


@pytest.mark.parametrize(
    "block",
    [
        {"type": "title", "text": ""},
        {"type": "title", "text": "   "},
        {"type": "title", "runs": [{"text": ""}]},
        {"type": "title", "runs": [{"text": "   "}]},
    ],
)
def test_error_title_block_must_be_nonempty(block):
    with pytest.raises(ValueError, match="(?:non-empty text|runs.*contain text)"):
        parse(blocks=json.dumps([block]))


@pytest.mark.parametrize("title", ["", "   ", 42, False])
def test_error_top_level_title_must_be_a_nonempty_string(title):
    with pytest.raises(ValueError, match="title must be a non-empty string"):
        parse(blocks=json.dumps([{"type": "body", "text": "Body"}]), title=title)


@pytest.mark.parametrize("kind", ["bulleted", "checklist"])
def test_error_list_item_text_must_match_rich_runs(kind):
    block = {
        "type": kind,
        "items": [{"text": "plain", "runs": [{"text": "rich", "bold": True}]}],
    }
    with pytest.raises(ValueError, match="text.*equal the concatenated run text"):
        parse(blocks=json.dumps([block]), title="T")


# --------------------------------------------------------------------------
# CLI dispatch — always private, exact payload, --json passthrough
# --------------------------------------------------------------------------

@pytest.fixture
def captured_private(monkeypatch):
    calls: list[dict] = []
    private_flags: list[bool] = []

    monkeypatch.setattr(private_mod, "require_private", lambda enabled: private_flags.append(enabled))

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(status="created", data={"identifier": "new-uuid", "blocksApplied": 2})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    return calls, private_flags


def test_cli_compose_sends_exact_payload(captured_private, capsys):
    calls, private_flags = captured_private
    doc = json.dumps(
        {
            "mode": "create",
            "title": "Weekly Review",
            "folder": "Work",
            "blocks": [
                {"type": "heading", "text": "Highlights"},
                {"type": "checklist", "items": ["Draft", "Publish"], "checked": [True, False]},
            ],
        }
    )
    rc = cli.main(["--json", "compose", "--blocks", json.dumps(json.loads(doc)["blocks"]), "--title", "Weekly Review", "--folder", "Work"])
    assert rc == 0
    assert calls == [
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Weekly Review",
            "folder": "Work",
            "blocks": [
                {"type": "heading", "text": "Highlights"},
                {
                    "type": "checklist",
                    "items": [
                        {"text": "Draft", "checked": True},
                        {"text": "Publish", "checked": False},
                    ],
                },
            ],
        }
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "created"
    assert out["identifier"] == "new-uuid"
    assert out["blocksApplied"] == 2


def test_cli_compose_always_requires_private_without_flag(captured_private):
    calls, private_flags = captured_private
    rc = cli.main(["compose", "--blocks", json.dumps([{"type": "body", "text": "x"}]), "--title", "T"])
    assert rc == 0
    # compose forces the private path even without --private on the command line.
    assert private_flags == [True]
    assert calls[0]["action"] == "compose_note"


def test_cli_compose_append_payload(captured_private):
    calls, _ = captured_private
    rc = cli.main(
        ["compose", "--unguarded", "--mode", "append", "--id", "UUID-9", "--blocks", json.dumps([{"type": "body", "text": "more"}])]
    )
    assert rc == 0
    assert calls[0] == {
        "action": "compose_note",
        "mode": "append",
        "identifier": "UUID-9",
        "blocks": [{"type": "body", "text": "more"}],
    }


@pytest.mark.parametrize(
    ("flag", "field", "value"),
    [
        (["--dry-run"], "dryRun", True),
        (["--if-revision", "sha256:before"], "ifRevision", "sha256:before"),
        (
            ["--preserve-attachments", "--dry-run"],
            "preserveAttachments",
            True,
        ),
        (
            ["--require-non-system-paper", "--dry-run"],
            "requireNonSystemPaper",
            True,
        ),
    ],
)
def test_cli_compose_append_guard_payload(captured_private, flag, field, value):
    calls, _ = captured_private
    rc = cli.main(
        [
            "compose",
            "--mode",
            "append",
            "--id",
            "UUID-9",
            "--blocks",
            json.dumps([{"type": "body", "text": "more"}]),
            *flag,
        ]
    )
    assert rc == 0
    assert calls[0][field] == value
    assert calls[0]["blocks"] == [{"type": "body", "text": "more"}]


def test_cli_compose_attachment_preserving_apply_payload(captured_private):
    calls, _ = captured_private
    rc = cli.main(
        [
            "compose",
            "--mode",
            "append",
            "--id",
            "UUID-9",
            "--blocks",
            json.dumps([{"type": "body", "text": "more"}]),
            "--if-revision",
            "sha256:body",
            "--if-attachment-snapshot-digest",
            "sha256:attachments",
            "--preserve-attachments",
            "--insert-before-heading",
            "Summary",
            "--insert-before-occurrence",
            "1",
            "--insert-before-expected-count",
            "1",
        ]
    )
    assert rc == 0
    assert calls[0]["preserveAttachments"] is True
    assert calls[0]["ifRevision"] == "sha256:body"
    assert calls[0]["ifAttachmentSnapshotDigest"] == "sha256:attachments"
    assert calls[0]["insertBefore"] == {
        "kind": "text",
        "text": "Summary",
        "scope": "body",
        "match": "equals",
        "occurrence": 1,
        "expectedCount": 1,
        "expectedStyle": "heading",
    }


def test_cli_compose_reads_file(tmp_path, captured_private):
    calls, _ = captured_private
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"title": "FromFile", "blocks": [{"type": "body", "text": "f"}]}))
    rc = cli.main(["compose", "--file", str(spec)])
    assert rc == 0
    assert calls[0]["title"] == "FromFile"
    assert calls[0]["blocks"] == [{"type": "body", "text": "f"}]


def test_cli_compose_validation_error_returns_1(captured_private, capsys):
    calls, _ = captured_private
    rc = cli.main(["--json", "compose", "--blocks", json.dumps([{"type": "link"}]), "--title", "T"])
    assert rc == 1
    assert not calls  # helper never called on bad input
    assert "url" in json.loads(capsys.readouterr().out)["message"]


def test_checklist_items_must_be_one_line() -> None:
    for text in ("Milk\nEggs", "Milk\rEggs", "Milk\u2028Eggs", "Milk\u2029Eggs"):
        with pytest.raises(ValueError, match="cannot contain CR, LF"):
            compose_mod.normalize_blocks([{"type": "checklist", "items": [text]}])
    assert compose_mod.normalize_blocks([{"type": "checklist", "items": ["Milk", "Eggs"]}])[0]["items"][1]["text"] == "Eggs"
