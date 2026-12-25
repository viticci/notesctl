from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from notesctl import template_render
from notesctl.notes_proto import ATTACHMENT_CHAR, DIVIDER_UTI
from tests.proto_builders import build_attribute_run, build_note_store_proto
from notesctl.store import NotesStore
from tests.proto_builders import encode_table
from notesctl.template_render import render_sample_template, render_template_export
from notesctl.template_schema import TemplateValidationError
from tests.fixtures import StoreBuilder


class StubStore:
    def __init__(self, blobs: dict[object, bytes] | None = None):
        self.blobs = blobs or {}

    def attachment_mergeable_data(self, reference):
        return self.blobs.get(reference)


def template(**overrides):
    value = {
        "schemaVersion": 1,
        "name": "qa-template",
        "extends": "standard-markdown",
    }
    value.update(overrides)
    return value


def note(*, blocks, attachments=None, token_runs=None, title="QA Note", note_id=1, identifier="NOTE-1"):
    return {
        "id": note_id,
        "identifier": identifier,
        "title": title,
        "folder": "Notes",
        "account": "iCloud",
        "created": "2026-07-10T10:00:00+02:00",
        "modified": "2026-07-10T10:01:00+02:00",
        "tags": ["qa", "render"],
        "blocks": blocks,
        "attachments": attachments or [],
        "tokenRuns": token_runs or [],
    }


def rich_link_attachment(identifier="IMAGE-LINK", url="https://cdn.example.com/image.png", **overrides):
    value = {
        "identifier": identifier,
        "kind": "url",
        "uti": "public.url",
        "title": "Preview image",
        "url": url,
    }
    value.update(overrides)
    return value


def rich_link_marker(identifier="IMAGE-LINK", *, text="\ufffc", runs=None, **overrides):
    value = {
        "style": "body",
        "text": text,
        "lineBreaksBefore": 1,
        "alignment": "left",
        "indent": 0,
        "blockQuote": False,
        "runs": runs
        or [
            {
                "text": "[attachment]",
                "attachmentMarker": True,
                "attachmentIdentifier": identifier,
                "attachmentUti": "public.url",
            }
        ],
    }
    value.update(overrides)
    return value


def italic_caption(text="Left: ChatGPT Work.", *, runs=None, **overrides):
    value = {
        "style": "body",
        "text": text,
        "lineBreaksBefore": 1,
        "alignment": "left",
        "indent": 0,
        "blockQuote": False,
        "runs": runs or [{"text": text, "italic": True}],
    }
    value.update(overrides)
    return value


@pytest.fixture
def gallery_export_case(tmp_path):
    first = tmp_path / "gallery sources" / "first.jpg"
    second = tmp_path / "gallery sources" / "second.png"
    first.parent.mkdir()
    first.write_bytes(b"first-image")
    second.write_bytes(b"second-image")
    first_child = {
        "id": 11,
        "identifier": "GALLERY-FIRST",
        "parentAttachmentId": 10,
        "kind": "image",
        "uti": "public.jpeg",
        "filename": "first.jpg",
        "paths": [str(first)],
    }
    second_child = {
        "id": 12,
        "identifier": "GALLERY-SECOND",
        "parentAttachmentId": 10,
        "kind": "image",
        "uti": "public.png",
        "filename": "second.png",
        "paths": [str(second)],
    }
    gallery = {
        "id": 10,
        "identifier": "GALLERY-PARENT",
        "kind": "other",
        "uti": "com.apple.notes.gallery",
        "filename": "",
        # Deliberately reverse the source list; rendering is stable by child ID.
        "children": [second_child, first_child],
    }
    blocks = [
        {
            "style": "body",
            "runs": [
                {"text": "Before "},
                {
                    "text": "[attachment]",
                    "attachmentMarker": True,
                    "attachmentIdentifier": "GALLERY-PARENT",
                    "attachmentUti": "com.apple.notes.gallery",
                },
                {"text": " after"},
            ],
        }
    ]
    return {
        "note": note(blocks=blocks, attachments=[gallery]),
        "gallery": gallery,
        "first": first,
        "second": second,
    }


def test_all_block_rules_quote_and_title_dedupe():
    blocks = [
        {"style": "title", "text": "QA Note", "runs": [{"text": "QA Note"}]},
        {"style": "heading", "text": "Heading"},
        {"style": "subheading", "text": "Subheading"},
        {"style": "body", "text": "First body"},
        {"style": "body", "text": "Quoted body", "blockQuote": True},
        {"style": "bulleted", "text": "Bullet one"},
        {"style": "bulleted", "text": "Bullet two"},
        {"style": "dashed", "text": "Dash"},
        {"style": "numbered", "text": "First"},
        {"style": "numbered", "text": "Second"},
        {"style": "checklist", "text": "Done", "checked": True},
        {"style": "checklist", "text": "Open", "checked": False},
        {"style": "monospaced", "text": "let x = 1"},
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], template())["markdown"]

    assert markdown.count("# QA Note") == 1
    assert "## Heading\n\n### Subheading" in markdown
    assert "First body\n\n> Quoted body" in markdown
    assert "- Bullet one\n- Bullet two" in markdown
    assert "- Dash" in markdown
    assert "1. First\n2. Second" in markdown
    assert "- [x] Done\n- [ ] Open" in markdown
    assert "```\nlet x = 1\n```" in markdown


def test_consecutive_code_lines_share_one_fence_that_outgrows_inner_backticks():
    # Notes stores one monospaced paragraph per code line.
    blocks = [
        {"style": "monospaced", "text": "echo ```", "lineBreaksBefore": 1},
        {"style": "monospaced", "text": "done", "lineBreaksBefore": 1},
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], template())["markdown"]

    assert "````\necho ```\ndone\n````" in markdown
    assert markdown.count("````") == 2


def test_code_blocks_keep_their_text_literal_inside_the_fence():
    # Notes auto-links a URL typed in code, and a code run can be bold. Inside a
    # fence, Markdown markup around them would read as part of the code.
    blocks = [
        {
            "style": "monospaced",
            "text": "curl https://x.example -B",
            "runs": [
                {"text": "curl "},
                {"text": "https://x.example", "link": "https://x.example"},
                {"text": " -"},
                {"text": "B", "bold": True},
            ],
        }
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], template())["markdown"]

    assert "```\ncurl https://x.example -B\n```" in markdown


def test_indented_paragraphs_and_fences_never_become_indented_code():
    # Four leading spaces start an indented code block in Markdown, so blocks
    # outside a list keep one indent level; list nesting is unchanged.
    blocks = [
        {"style": "body", "text": "Indented twice", "indent": 2},
        {"style": "monospaced", "text": "let x = 1", "indent": 3},
        {"style": "bulleted", "text": "Parent"},
        {"style": "bulleted", "text": "Child", "indent": 1},
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks, title="")], template())["markdown"]

    assert markdown == "  Indented twice\n\n  ```\n  let x = 1\n  ```\n\n- Parent\n  - Child\n"


def test_nested_numbered_items_number_per_level_under_the_parent_text():
    blocks = [
        {"style": "numbered", "text": "Step one"},
        {"style": "numbered", "text": "Detail a", "indent": 1},
        {"style": "numbered", "text": "Detail b", "indent": 1},
        {"style": "numbered", "text": "Step two"},
        {"style": "body", "text": "Remember the coupons"},
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], template())["markdown"]

    assert "1. Step one\n   1. Detail a\n   2. Detail b\n2. Step two\n\nRemember the coupons" in markdown


def test_blank_lines_lists_and_quotes_match_the_plain_export():
    def line(style, text, breaks, **extra):
        return {"style": style, "text": text, "runs": [{"text": text}], "lineBreaksBefore": breaks, **extra}

    blocks = [
        line("body", "One", 0),
        line("body", "Two", 3),
        line("numbered", "four", 2, listStart=4),
        line("numbered", "five", 1),
        line("heading", "", 1),
        line("body", "quoted", 2, blockQuote=True),
        line("body", "still quoted", 2, blockQuote=True, quoteContinues=True),
        line("body", "    not code", 2),
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks, title="")], template())["markdown"]

    assert markdown == "One\n\n\nTwo\n\n4. four\n5. five\n\n\n> quoted\n>\n> still quoted\n\n  not code\n"


def test_a_soft_line_break_stays_inside_its_block():
    def block(style, text, **extra):
        return {"style": style, "text": text, "runs": [{"text": text}], **extra}

    blocks = [
        block("heading", "Two\nlines"),
        block("numbered", "Step\none"),
        block("checklist", "Milk\nwhole", indent=1, checked=True),
        block("body", "Body\ntext"),
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks, title="")], template())["markdown"]

    assert markdown == "## Two lines\n\n1. Step  \n   one\n\n   - [x] Milk  \n     whole\n\nBody  \ntext\n"


def test_native_divider_exports_as_a_thematic_break_without_warnings(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-divider")
    folder = builder.add_folder("Notes", account)
    divider_id = "D4E5F6A7-B8C9-0123-DEF1-234567890123"
    text = f"Before divider\n{ATTACHMENT_CHAR}\nAfter divider"
    runs = [
        build_attribute_run(len("Before divider\n")),
        build_attribute_run(1, attachment_id=divider_id, attachment_uti=DIVIDER_UTI),
        build_attribute_run(len("\nAfter divider")),
    ]
    payload = gzip.compress(build_note_store_proto(text, runs))
    note_id = builder.add_note("Before divider", folder, account, body=payload)
    builder.add_inline_token(note_id, uti=DIVIDER_UTI, alt_text="", token="", identifier=divider_id)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        result = render_template_export(store, [store.get_note(note_id)], template())

    assert "Before divider\n\n---\n\nAfter divider" in result["markdown"]
    assert result["warnings"] == []


def test_title_fallback_only_when_decoded_title_is_absent():
    without_title = note(blocks=[{"style": "body", "text": "Body"}])
    with_title = note(
        blocks=[
            {"style": "title", "text": "QA Note"},
            {"style": "body", "text": "Body"},
        ]
    )

    first = render_template_export(StubStore(), [without_title], template())["markdown"]
    second = render_template_export(StubStore(), [with_title], template())["markdown"]

    assert first.count("# QA Note") == 1
    assert second.count("# QA Note") == 1


@pytest.mark.parametrize(
    ("style", "expected_prefix"),
    [
        ("body", "**QA Note**"),
        ("heading", "## **QA Note**"),
        ("checklist", "- [ ] **QA Note**"),
    ],
)
def test_title_fallback_does_not_duplicate_first_paragraph_with_computed_title(style, expected_prefix):
    block = {
        "style": style,
        "text": "QA Note",
        "runs": [{"text": "QA Note", "bold": True}],
    }
    if style == "checklist":
        block["checked"] = False

    markdown = render_template_export(StubStore(), [note(blocks=[block])], template())["markdown"]

    assert markdown.startswith(expected_prefix)
    assert markdown.count("QA Note") == 1
    assert not markdown.startswith("# QA Note\n")


def test_title_fallback_recognizes_computed_title_truncation():
    paragraph = "A" * 200
    computed_title = paragraph[:160]

    markdown = render_template_export(
        StubStore(),
        [note(blocks=[{"style": "body", "text": paragraph}], title=computed_title)],
        template(),
    )["markdown"]

    assert markdown == paragraph + "\n"


def test_title_fallback_recognizes_persisted_computed_title_ellipsis():
    paragraph = "Long persisted Notes title " + ("x" * 100)
    computed_title = paragraph[:67] + "\u2026"

    markdown = render_template_export(
        StubStore(),
        [note(blocks=[{"style": "body", "text": paragraph}], title=computed_title)],
        template(),
    )["markdown"]

    assert markdown == paragraph + "\n"


def test_title_fallback_does_not_treat_arbitrary_short_ellipsis_as_computed_title():
    paragraph = "Roadmap for the full release"

    markdown = render_template_export(
        StubStore(),
        [note(blocks=[{"style": "body", "text": paragraph}], title="Roadmap\u2026")],
        template(),
    )["markdown"]

    assert markdown.startswith("# Roadmap\u2026\n\n")
    assert paragraph in markdown


def test_inline_order_is_inner_to_outer_and_adjacent_runs_coalesce():
    inline_order = [
        "superscript",
        "subscript",
        "strikethrough",
        "underline",
        "italic",
        "bold",
        "color",
        "link",
        "highlight",
    ]
    value = template(
        inlineOrder=inline_order,
        rules={
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[info_box]",
                "after": "[/info_box]",
            },
            "inline.color": {
                "mode": "pattern",
                "value": "[color={{color}}]{{content}}[/color]",
            },
        },
    )
    blocks = [
        {
            "style": "body",
            "runs": [
                {"text": "Blue ", "bold": True, "highlight": "Blue"},
                {"text": "advisory", "bold": True, "highlight": "Blue"},
                {"text": " ", "bold": False},
                {"text": "both", "italic": True, "underlined": True, "strikethrough": True},
                {"text": " ", "bold": False},
                {"text": "color", "color": "#3366FF"},
                {"text": " ", "bold": False},
                {"text": "linked", "link": "https://example.com/a b"},
                {"text": " x"},
                {"text": "2", "superscript": 1},
                {"text": " H"},
                {"text": "2", "superscript": -1},
                {"text": "O"},
            ],
        }
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], value)["markdown"]

    assert "[info_box]**Blue advisory**[/info_box]" in markdown
    assert "*<u>~~both~~</u>*" in markdown
    assert "[color=#3366FF]color[/color]" in markdown
    assert "[linked](https://example.com/a%20b)" in markdown
    assert "x<sup>2</sup> H<sub>2</sub>O" in markdown
    assert markdown.count("[info_box]") == 1


def test_rule_modes_pattern_line_prefix_plain_and_omit():
    value = template(
        rules={
            "document.header": {"mode": "pattern", "value": "---\ntitle: {{title}}\n---\n"},
            "block.heading": {"mode": "linePrefix", "value": "HEAD: ", "join": "paragraph"},
            "block.subheading": {"mode": "omit", "join": "paragraph"},
            "block.body": {"mode": "plain", "join": "paragraph"},
        }
    )
    blocks = [
        {"style": "heading", "text": "One\nTwo"},
        {"style": "subheading", "text": "Hidden"},
        {"style": "body", "text": "Visible"},
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], value)["markdown"]

    assert markdown.startswith("---\ntitle: QA Note\n---\n# QA Note")
    assert "HEAD: One\nHEAD: Two" in markdown
    assert "Hidden" not in markdown
    assert "Visible" in markdown


def test_wrap_rules_substitute_note_and_element_context():
    value = template(
        rules={
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[{{title}}|{{uuid}}|{{folder}}|{{account}}|{{highlight}}|{{color}}|{{content}}]",
                "after": "[{{id}}|{{tags}}]",
            }
        }
    )
    blocks = [
        {
            "style": "body",
            "runs": [{"text": "Blue advisory", "highlight": "Blue", "color": "#3366FF"}],
        }
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], value)["markdown"]

    assert (
        "[QA Note|NOTE-1|Notes|iCloud|Blue|#3366FF|Blue advisory]"
        "Blue advisory[1|qa, render]"
    ) in markdown


def test_literal_macstories_wrap_is_unchanged():
    value = template(
        inlineOrder=[
            "superscript",
            "subscript",
            "strikethrough",
            "underline",
            "italic",
            "color",
            "link",
            "bold",
            "highlight",
        ],
        rules={
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[info_box]",
                "after": "[/info_box]",
            }
        }
    )
    blocks = [
        {
            "style": "body",
            "runs": [{"text": "Blue advisory", "highlight": "Blue", "bold": True}],
        }
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], value)["markdown"]

    assert "[info_box]**Blue advisory**[/info_box]" in markdown


def test_inline_rules_wrap_the_run_core_and_a_split_link_stays_one_link():
    url = "https://www.macstories.net/stories/ios-26-review/"
    blocks = [
        {"style": "body", "runs": [{"text": "Deadline: ", "bold": True}, {"text": "Friday at noon"}]},
        {
            "style": "body",
            "runs": [
                {"text": "Read the "},
                {"text": "iOS 26", "link": url, "bold": True},
                {"text": " review", "link": url},
                {"text": " today"},
            ],
        },
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], template())["markdown"]

    assert "**Deadline:** Friday at noon" in markdown
    assert f"Read the [**iOS 26** review]({url}) today" in markdown

    # Rules ordered after the link wrap the whole link once.
    outer_highlight = template(
        inlineOrder=[
            "superscript",
            "subscript",
            "strikethrough",
            "underline",
            "italic",
            "bold",
            "color",
            "link",
            "highlight",
        ],
        rules={"inline.highlight.blue": {"mode": "wrap", "before": "[info_box]", "after": "[/info_box]"}},
    )
    blocks = [
        {
            "style": "body",
            "runs": [
                {"text": "iOS 26", "link": url, "bold": True, "highlight": "Blue"},
                {"text": " review ", "link": url, "highlight": "Blue"},
            ],
        }
    ]

    markdown = render_template_export(StubStore(), [note(blocks=blocks)], outer_highlight)["markdown"]

    assert f"[info_box][**iOS 26** review]({url})[/info_box]" in markdown


def test_multi_note_separator_and_metadata_placeholders():
    value = template(
        rules={
            "document.header": {
                "mode": "pattern",
                "value": "[{{id}}|{{uuid}}|{{folder}}|{{account}}|{{tags}}]\n",
            },
            "document.separator": {"mode": "pattern", "value": "\n<SEP>\n"},
        }
    )
    notes = [
        note(blocks=[{"style": "body", "text": "One"}], title="First", note_id=1, identifier="UUID-1"),
        note(blocks=[{"style": "body", "text": "Two"}], title="Second", note_id=2, identifier="UUID-2"),
    ]

    markdown = render_template_export(StubStore(), notes, value)["markdown"]

    assert markdown.count("<SEP>") == 1
    assert "[1|UUID-1|Notes|iCloud|qa, render]" in markdown
    assert "[2|UUID-2|Notes|iCloud|qa, render]" in markdown


def test_multi_note_separator_uses_following_note_metadata_at_each_boundary():
    value = template(
        rules={
            "document.separator": {
                "mode": "pattern",
                "value": "\n<NEXT {{id}}:{{title}}>\n",
            }
        }
    )
    notes = [
        note(blocks=[{"style": "body", "text": "One"}], title="First", note_id=1, identifier="UUID-1"),
        note(blocks=[{"style": "body", "text": "Two"}], title="Second", note_id=2, identifier="UUID-2"),
        note(blocks=[{"style": "body", "text": "Three"}], title="Third", note_id=3, identifier="UUID-3"),
    ]

    markdown = render_template_export(StubStore(), notes, value)["markdown"]

    assert markdown.count("<NEXT") == 2
    assert "<NEXT 2:Second>" in markdown
    assert "<NEXT 3:Third>" in markdown
    assert "<NEXT 1:First>" not in markdown


def test_inline_attachment_identity_controls_placement_and_tokens_are_skipped(tmp_path):
    image_source = tmp_path / "source one" / "photo (one).png"
    file_source = tmp_path / "source two" / "photo (one).png"
    image_source.parent.mkdir()
    file_source.parent.mkdir()
    image_source.write_bytes(b"image")
    file_source.write_bytes(b"file")
    attachments = [
        {
            "id": 2,
            "identifier": "FILE-ID",
            "kind": "other",
            "uti": "public.data",
            "filename": "photo (one).png",
            "paths": [str(file_source)],
        },
        {
            "id": 1,
            "identifier": "IMAGE-ID",
            "kind": "image",
            "uti": "public.png",
            "filename": "photo (one).png",
            "paths": [str(image_source)],
        },
        {
            "id": 3,
            "identifier": "TOKEN-ID",
            "kind": "other",
            "uti": "com.apple.notes.inlinetextattachment.hashtag",
            "filename": "secret-token",
            "paths": [],
        },
    ]
    blocks = [
        {
            "style": "body",
            "runs": [
                {"text": "Before "},
                {
                    "text": "[attachment]",
                    "attachmentIdentifier": "IMAGE-ID",
                    "attachmentUti": "public.png",
                },
                {"text": " after"},
                {
                    "text": "[attachment]",
                    "attachmentIdentifier": "TOKEN-ID",
                    "attachmentUti": "com.apple.notes.inlinetextattachment.hashtag",
                },
            ],
        }
    ]
    output = tmp_path / "Export (QA).md"
    assets_dir = tmp_path / "assets (QA)"

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=attachments)],
        template(),
        output_path=output,
        assets_dir=assets_dir,
    )

    assert len(result["assets"]) == 2
    assert len(set(result["assets"])) == 2
    assert all(Path(path).is_file() for path in result["assets"])
    assert result["markdown"].count("assets%20%28QA%29/photo%20%28one%29-") == 2
    assert result["markdown"].index("![photo") < result["markdown"].index("[photo", result["markdown"].index("![photo") + 2)
    assert "[attachment]" not in result["markdown"]
    assert "\ufffc" not in result["markdown"]
    assert "secret-token" not in result["markdown"]
    assert output.read_text() == result["markdown"]


def test_inline_token_metadata_preserves_display_text_and_uses_link_rule():
    hashtag_id = "HASHTAG-ID"
    mention_id = "MENTION-ID"
    link_id = "LINK-ID"
    blocks = [
        {
            "style": "body",
            "runs": [
                {
                    "text": "[attachment]",
                    "attachmentMarker": True,
                    "attachmentIdentifier": hashtag_id,
                    "attachmentUti": "com.apple.notes.inlinetextattachment.hashtag",
                },
                {"text": " "},
                {
                    "text": "[attachment]",
                    "attachmentMarker": True,
                    "attachmentIdentifier": mention_id,
                    "attachmentUti": "com.apple.notes.inlinetextattachment.mention",
                },
                {"text": " "},
                {
                    "text": "[attachment]",
                    "attachmentMarker": True,
                    "attachmentIdentifier": link_id,
                    "attachmentUti": "com.apple.notes.inlinetextattachment.link",
                },
            ],
        }
    ]
    token_runs = [
        {
            "identifier": hashtag_id,
            "uti": "com.apple.notes.inlinetextattachment.hashtag",
            "altText": "#notesctl",
            "tokenContentIdentifier": "notesctl",
        },
        {
            "identifier": mention_id,
            "uti": "com.apple.notes.inlinetextattachment.mention",
            "altText": "@Editor",
            "tokenContentIdentifier": "contact-federico",
        },
        {
            "identifier": link_id,
            "uti": "com.apple.notes.inlinetextattachment.link",
            "altText": "Export section",
            "tokenContentIdentifier": "applenotes://showNote?identifier=NOTE&paragraphID=SECTION",
        },
    ]
    value = template(
        rules={
            "inline.link": {
                "mode": "pattern",
                "value": "<{{content}}|{{url}}>",
            }
        }
    )

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, token_runs=token_runs)],
        value,
    )

    assert "#notesctl @Editor" in result["markdown"]
    assert "<Export section|applenotes://showNote?identifier=NOTE&paragraphID=SECTION>" in result["markdown"]
    assert result["warnings"] == []


def test_gallery_children_copy_as_stable_image_assets(gallery_export_case, tmp_path):
    output = tmp_path / "gallery.md"

    result = render_template_export(
        StubStore(),
        [gallery_export_case["note"]],
        template(),
        output_path=output,
    )

    assert len(result["assets"]) == 2
    assert [Path(path).read_bytes() for path in result["assets"]] == [b"first-image", b"second-image"]
    assert result["markdown"].index("![first.jpg](") < result["markdown"].index("![second.png](")
    assert result["markdown"].count("![first.jpg](") == 1
    assert result["markdown"].count("![second.png](") == 1
    assert all(Path(path).parent.name == "gallery.assets" for path in result["assets"])
    assert result["warnings"] == []


def test_gallery_children_reference_original_images(gallery_export_case):
    result = render_template_export(
        StubStore(),
        [gallery_export_case["note"]],
        template(assets={"mode": "reference", "pathStyle": "absolute"}),
    )

    assert result["assets"] == [
        str(gallery_export_case["first"].resolve()),
        str(gallery_export_case["second"].resolve()),
    ]
    assert str(gallery_export_case["first"].resolve()).replace(" ", "%20") in result["markdown"]
    assert str(gallery_export_case["second"].resolve()).replace(" ", "%20") in result["markdown"]
    assert result["warnings"] == []


def test_gallery_children_obey_global_asset_omit_without_warnings(gallery_export_case):
    result = render_template_export(
        StubStore(),
        [gallery_export_case["note"]],
        template(assets={"mode": "omit"}),
    )

    assert result["assets"] == []
    assert "first.jpg" not in result["markdown"]
    assert "second.png" not in result["markdown"]
    assert result["warnings"] == []


def test_gallery_warns_for_only_the_missing_child_and_keeps_other_images(gallery_export_case, tmp_path):
    gallery_export_case["second"].unlink()

    result = render_template_export(
        StubStore(),
        [gallery_export_case["note"]],
        template(),
        output_path=tmp_path / "gallery.md",
    )

    assert len(result["assets"]) == 1
    assert "![first.jpg](" in result["markdown"]
    assert "second.png" not in result["markdown"]
    assert result["warnings"] == [
        {
            "code": "missing_asset",
            "message": "Attachment has no readable asset file",
            "noteId": 1,
            "attachmentIdentifier": "GALLERY-SECOND",
        }
    ]


def test_empty_gallery_warns_without_fabricating_an_asset():
    gallery = {
        "id": 10,
        "identifier": "EMPTY-GALLERY",
        "kind": "other",
        "uti": "com.apple.notes.gallery",
        "children": [],
    }

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[gallery])],
        template(),
    )

    assert result["assets"] == []
    assert result["warnings"] == [
        {
            "code": "gallery_children_missing",
            "message": "Gallery attachment has no available image children",
            "noteId": 1,
            "attachmentIdentifier": "EMPTY-GALLERY",
        }
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"assets": {"mode": "omit"}},
        {"rules": {"attachment.image": {"mode": "omit"}}},
    ],
)
def test_empty_gallery_is_silent_when_images_are_explicitly_omitted(overrides):
    gallery = {
        "id": 10,
        "identifier": "EMPTY-GALLERY",
        "kind": "other",
        "uti": "com.apple.notes.gallery",
        "children": [],
    }

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[gallery])],
        template(**overrides),
    )

    assert result["assets"] == []
    assert result["warnings"] == []


def test_gallery_and_child_markers_do_not_duplicate_image_placement(gallery_export_case, tmp_path):
    gallery_export_case["note"]["blocks"][0]["runs"].extend(
        [
            {"text": " then child "},
            {
                "text": "[attachment]",
                "attachmentMarker": True,
                "attachmentIdentifier": "GALLERY-FIRST",
                "attachmentUti": "public.jpeg",
            },
        ]
    )

    result = render_template_export(
        StubStore(),
        [gallery_export_case["note"]],
        template(),
        output_path=tmp_path / "gallery.md",
    )

    assert result["markdown"].count("![first.jpg](") == 1
    assert result["markdown"].count("![second.png](") == 1
    assert len(result["assets"]) == 2
    assert result["warnings"] == []


def test_literal_bracketed_attachment_text_is_never_consumed(tmp_path):
    source = tmp_path / "image.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "image.png",
        "paths": [str(source)],
    }
    blocks = [{"style": "body", "runs": [{"text": "Literal [attachment] stays"}]}]

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[attachment])],
        template(assets={"mode": "reference", "pathStyle": "absolute"}),
    )

    assert "Literal [attachment] stays" in result["markdown"]
    assert "![image.png]" in result["markdown"]


def test_decoded_unidentified_attachment_marker_uses_provenance_flag(tmp_path):
    source = tmp_path / "image.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "image.png",
        "paths": [str(source)],
    }
    blocks = [{"style": "body", "runs": [{"text": "[attachment]", "attachmentMarker": True}]}]

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[attachment])],
        template(assets={"mode": "reference", "pathStyle": "absolute"}),
    )

    assert "![image.png]" in result["markdown"]
    assert result["markdown"].count("![image.png]") == 1


def test_unidentified_markers_fall_back_to_first_unplaced_attachment(tmp_path):
    source = tmp_path / "fallback.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "FALLBACK",
        "kind": "image",
        "uti": "public.png",
        "filename": "fallback.png",
        "paths": [str(source)],
    }
    blocks = [{"style": "body", "text": "Before \ufffc after"}]

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[attachment])],
        template(assets={"mode": "reference", "pathStyle": "absolute"}),
    )

    assert "![fallback.png]" in result["markdown"]
    assert "\ufffc" not in result["markdown"]
    assert result["assets"] == [str(source.resolve())]


def test_unidentified_markers_and_trailing_attachments_use_creation_order(tmp_path):
    attachments = []
    # NotesStore returns attachment relationships newest first.
    for attachment_id, name in ((30, "third.png"), (20, "second.png"), (10, "first.png")):
        source = tmp_path / name
        source.write_bytes(b"png")
        attachments.append(
            {
                "id": attachment_id,
                "identifier": name.upper(),
                "kind": "image",
                "uti": "public.png",
                "filename": name,
                "paths": [str(source)],
            }
        )
    blocks = [{"style": "body", "text": "A \ufffc B \ufffc"}]

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=attachments, title="")],
        template(assets={"mode": "reference", "pathStyle": "absolute"}),
    )

    markdown = result["markdown"]
    assert markdown.index("![first.png]") < markdown.index(" B ") < markdown.index("![second.png]")
    assert markdown.index("![second.png]") < markdown.index("![third.png]")


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("name", ["scan\\page.png", "\u6587" * 82 + ".png"])
def test_awkward_source_names_still_copy_their_asset(tmp_path, monkeypatch, name, hosted):
    # A backslash is not allowed in a hosted name component, and 246 bytes of
    # name plus the identity digest overflows the 255-byte component limit.
    from argparse import Namespace

    from notesctl.host_capabilities import CapabilityBundle
    from notesctl.output_capabilities import (
        HOST_ACTIVE_ENV,
        OUTPUT_CAPABILITY_ENV,
        finalize_output_receipts,
        output_environment,
        validate_output_metadata,
    )
    from notesctl.output_capability_plan import plan_output_destinations

    source = tmp_path / name
    source.write_bytes(b"png")
    attachment = {
        "id": 11,
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": name,
        "paths": [str(source)],
    }
    destination = tmp_path / "export.md"
    output_path, assets_dir, bundle = str(destination), None, None
    if hosted:
        bundle = CapabilityBundle()
        rewritten = plan_output_destinations(
            ["export", "--note", "42", "--template", "editorial", "--output", str(destination)],
            Namespace(command="export", template="editorial", template_file=None),
            bundle,
        )
        metadata = validate_output_metadata(bundle.output_metadata, bundle)
        monkeypatch.setenv(OUTPUT_CAPABILITY_ENV, output_environment(metadata))
        monkeypatch.setenv(HOST_ACTIVE_ENV, "1")
        output_path = rewritten[rewritten.index("--output") + 1]
        assets_dir = rewritten[rewritten.index("--assets-dir") + 1]
    try:
        result = render_template_export(
            StubStore(),
            [note(blocks=[], attachments=[attachment])],
            template(),
            output_path=output_path,
            assets_dir=assets_dir,
        )
    finally:
        if bundle is not None:
            finalize_output_receipts(bundle.output_receipts, success=True)
            bundle.close()

    assert result["warnings"] == []
    [copied] = (tmp_path / "export.assets").iterdir()
    assert copied.read_bytes() == b"png"
    assert len(copied.name.encode()) <= 255
    assert "\\" not in copied.name


@pytest.mark.parametrize(
    ("name", "expected"),
    [(".zshenv", "zshenv-"), ("-rf", "rf-"), ("x\u202etxt.command", "x_txt-")],
)
def test_asset_copies_clean_names_like_attachment_exports(tmp_path, name, expected):
    """Copied assets get no leading dot or dash and no bidi characters (R9)."""

    (tmp_path / "src").mkdir()
    source = tmp_path / "src" / name
    source.write_bytes(b"data")
    attachment = {
        "id": 11,
        "identifier": "FILE",
        "kind": "file",
        "uti": "public.data",
        "filename": name,
        "paths": [str(source)],
    }
    render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(),
        output_path=str(tmp_path / "export.md"),
    )

    [copied] = (tmp_path / "export.assets").iterdir()
    assert copied.name.startswith(expected)


def test_missing_asset_warns_structurally_and_leaves_no_dead_link(tmp_path):
    attachment = {
        "identifier": "MISSING-ID",
        "kind": "image",
        "uti": "public.png",
        "filename": "missing.png",
        "paths": [str(tmp_path / "missing.png")],
    }
    blocks = [
        {
            "style": "body",
            "runs": [
                {
                    "text": "[attachment]",
                    "attachmentIdentifier": "MISSING-ID",
                    "attachmentUti": "public.png",
                }
            ],
        }
    ]

    result = render_template_export(StubStore(), [note(blocks=blocks, attachments=[attachment])], template())

    assert "missing.png" not in result["markdown"]
    assert result["warnings"] == [
        {
            "code": "missing_asset",
            "message": "Attachment has no readable asset file",
            "noteId": 1,
            "attachmentIdentifier": "MISSING-ID",
        }
    ]


def test_assets_omit_skips_files_without_warning(tmp_path):
    source = tmp_path / "skip.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "SKIP",
        "kind": "image",
        "uti": "public.png",
        "filename": "skip.png",
        "paths": [str(source)],
    }

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(assets={"mode": "omit", "pathStyle": "relative"}),
    )

    assert "skip.png" not in result["markdown"]
    assert result["assets"] == []
    assert result["warnings"] == []


def test_output_infers_export_stem_assets_directory(tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    output = tmp_path / "my export.md"

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(),
        output_path=output,
    )

    copied = Path(result["assets"][0])
    assert copied.is_file()
    assert copied.parent == tmp_path / "my export.assets"
    assert "my%20export.assets/source-" in result["markdown"]
    assert result["assets"] == [str(copied.resolve())]


def test_asset_names_are_stable_across_repeated_exports(tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(b"first")
    attachment = {
        "id": 12,
        "identifier": "STABLE-IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    output = tmp_path / "stable.md"
    target_note = note(blocks=[], attachments=[attachment])

    first = render_template_export(StubStore(), [target_note], template(), output_path=output)
    source.write_bytes(b"second")
    second = render_template_export(StubStore(), [target_note], template(), output_path=output)

    assert first["assets"] == second["assets"]
    assert first["markdown"] == second["markdown"]
    assert Path(second["assets"][0]).read_bytes() == b"second"
    assert len(list((tmp_path / "stable.assets").iterdir())) == 1


def test_attachment_rule_omit_has_no_asset_side_effects(tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    output = tmp_path / "omitted.md"

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(rules={"attachment.image": {"mode": "omit"}}),
        output_path=output,
    )

    assert result["assets"] == []
    assert not (tmp_path / "omitted.assets").exists()
    assert "source.png" not in result["markdown"]


def test_existing_symlink_asset_destination_is_rejected(tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(b"first")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    output = tmp_path / "export.md"
    first = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(),
        output_path=output,
    )
    asset = Path(first["assets"][0])
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"untouched")
    asset.unlink()
    asset.symlink_to(outside)
    source.write_bytes(b"second")

    second = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(),
        output_path=output,
    )

    assert outside.read_bytes() == b"untouched"
    assert asset.is_symlink()
    assert second["assets"] == []
    assert second["warnings"][0]["code"] == "asset_copy_failed"


def test_symlink_assets_root_is_rejected(tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    real_root = tmp_path / "real-assets"
    real_root.mkdir()
    linked_root = tmp_path / "linked-assets"
    linked_root.symlink_to(real_root, target_is_directory=True)

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(),
        assets_dir=linked_root,
    )

    assert result["assets"] == []
    assert list(real_root.iterdir()) == []
    assert result["warnings"][0]["code"] == "asset_copy_failed"


@pytest.mark.parametrize("directory", ["../escaped", "/tmp/escaped"])
def test_template_asset_directory_cannot_escape_output_parent(tmp_path, directory):
    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }

    with pytest.raises(TemplateValidationError) as caught:
        render_template_export(
            StubStore(),
            [note(blocks=[], attachments=[attachment])],
            template(assets={"mode": "copy", "pathStyle": "relative", "directory": directory}),
            output_path=tmp_path / "export.md",
        )
    assert caught.value.errors[0]["path"] == "$.assets.directory"


def test_asset_directory_rechecks_metadata_placeholders_after_substitution(tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    unsafe_note = note(blocks=[], attachments=[attachment], title="../escaped")

    with pytest.raises(ValueError, match="assets.directory"):
        render_template_export(
            StubStore(),
            [unsafe_note],
            template(assets={"mode": "copy", "pathStyle": "relative", "directory": "{{title}}.assets"}),
            output_path=tmp_path / "export.md",
        )


@pytest.mark.parametrize(
    ("kind", "uti", "filename", "expected"),
    [
        ("image", "public.png", "image.png", "![image.png]"),
        ("audio", "public.mpeg-4-audio", "audio.m4a", "[audio.m4a]"),
        ("video", "public.mpeg-4", "video.mp4", "[video.mp4]"),
        ("pdf", "com.adobe.pdf", "document.pdf", "[document.pdf]"),
        ("scan", "com.apple.notes.scan", "scan.png", "![scan.png]"),
        ("other", "public.data", "file.bin", "[file.bin]"),
    ],
)
def test_source_backed_attachment_rules_reference_original_files(tmp_path, kind, uti, filename, expected):
    source = tmp_path / filename
    source.write_bytes(kind.encode())
    attachment = {
        "identifier": kind.upper(),
        "kind": kind,
        "uti": uti,
        "filename": filename,
        "paths": [str(source)],
    }

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(assets={"mode": "reference", "pathStyle": "absolute"}),
    )

    assert expected in result["markdown"]
    assert str(source.resolve()) in result["markdown"]
    assert result["assets"] == [str(source.resolve())]


def test_url_and_map_attachment_rules_need_no_asset_file():
    attachments = [
        {
            "identifier": "URL",
            "kind": "url",
            "uti": "public.url",
            "title": "Example",
            "url": "https://example.com/a b",
        },
        {
            "identifier": "MAP",
            "kind": "map",
            "uti": "com.apple.mapkit.map-item",
            "title": "Map",
            "url": "https://maps.apple.com/?q=Rome Italy",
        },
    ]

    result = render_template_export(StubStore(), [note(blocks=[], attachments=attachments)], template())

    assert "[Example](https://example.com/a%20b)" in result["markdown"]
    assert "[Map](https://maps.apple.com/?q=Rome%20Italy)" in result["markdown"]
    assert result["assets"] == []
    assert result["warnings"] == []


@pytest.mark.parametrize(
    "suffix",
    [
        "apng",
        "avif",
        "bmp",
        "gif",
        "heic",
        "heif",
        "ico",
        "jfif",
        "jpeg",
        "jpg",
        "jxl",
        "png",
        "svg",
        "svgz",
        "tif",
        "tiff",
        "webp",
    ],
)
def test_rich_link_image_detection_accepts_common_case_insensitive_extensions(suffix):
    url = f"https://cdn.example.com/previews/IMAGE.{suffix.upper()}?width=1200#hero"
    attachment = rich_link_attachment(url=url)

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(options={"richLinkImages": True}),
    )

    assert f"![Preview image]({url})" in result["markdown"]
    assert result["assets"] == []
    assert result["warnings"] == []


def test_rich_link_image_detection_decodes_only_the_url_path():
    url = "https://cdn.example.com/previews/image.%70%6e%67?download=photo.exe#still-an-image"

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[rich_link_attachment(url=url)])],
        template(options={"richLinkImages": True}),
    )

    assert f"![Preview image]({url})" in result["markdown"]


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn.example.com/previews/image",
        "https://cdn.example.com/previews/image.png.exe",
        "https://cdn.example.com/download?file=image.png",
        "ftp://cdn.example.com/previews/image.png",
        "file:///tmp/image.png",
        "https:///previews/image.png",
        "https://[broken/previews/image.png",
        "https://cdn.example.com:not-a-port/previews/image.png",
    ],
)
def test_rich_link_image_detection_rejects_non_image_and_malformed_urls(url):
    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[rich_link_attachment(url=url)])],
        template(options={"richLinkImages": True}),
    )

    assert "[Preview image](" in result["markdown"]
    assert "![Preview image](" not in result["markdown"]


@pytest.mark.parametrize("options", [{}, {"richLinkImages": False}])
def test_rich_link_image_option_off_preserves_standard_url_links(options):
    url = "https://cdn.example.com/previews/image.png"

    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[rich_link_attachment(url=url)])],
        template(options=options) if options else template(),
    )

    assert f"[Preview image]({url})" in result["markdown"]
    assert f"![Preview image]({url})" not in result["markdown"]


def test_following_italic_paragraph_becomes_rich_link_image_alt_and_is_consumed():
    url = "https://cdn.example.com/previews/chatgpt.png"
    caption_runs = [
        {"text": "Left", "italic": True},
        {"text": ":", "italic": True},
        {"text": " "},
        {"text": "ChatGPT", "italic": True},
        {"text": " ", "italic": True},
        {"text": "Work", "italic": True},
        {"text": ".", "italic": True},
    ]
    blocks = [
        rich_link_marker(),
        italic_caption(runs=caption_runs),
    ]

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[rich_link_attachment(url=url)], title="")],
        template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "followingItalicParagraph",
            }
        ),
    )

    assert result["markdown"] == f"![Left: ChatGPT Work.]({url})\n"
    assert result["markdown"].count("Left: ChatGPT Work.") == 1
    assert "*Left: ChatGPT Work.*" not in result["markdown"]
    assert result["assets"] == []
    assert result["warnings"] == []


def test_rich_link_image_caption_and_alt_context_are_markdown_escaped():
    url = "https://cdn.example.com/previews/escape.png"
    caption = r"Left [draft]\final"

    result = render_template_export(
        StubStore(),
        [
            note(
                blocks=[rich_link_marker(), italic_caption(caption)],
                attachments=[rich_link_attachment(url=url)],
                title="",
            )
        ],
        template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "followingItalicParagraph",
            },
            rules={
                "attachment.url.image": {
                    "mode": "pattern",
                    "value": "![{{caption}}]({{url}}) alt={{alt}}",
                }
            },
        ),
    )

    escaped = r"Left \[draft\]\\final"
    assert result["markdown"] == f"![{escaped}]({url}) alt={escaped}\n"


def test_caption_mode_none_keeps_the_italic_paragraph():
    url = "https://cdn.example.com/previews/no-caption.png"

    result = render_template_export(
        StubStore(),
        [
            note(
                blocks=[rich_link_marker(), italic_caption()],
                attachments=[rich_link_attachment(url=url)],
                title="",
            )
        ],
        template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "none",
            }
        ),
    )

    assert result["markdown"] == f"![Preview image]({url})\n\n*Left: ChatGPT Work.*\n"


@pytest.mark.parametrize(
    "caption_block",
    [
        italic_caption(lineBreaksBefore=2),
        italic_caption(lineBreaksBefore=True),
        italic_caption(
            runs=[
                {"text": "Left: ", "italic": True},
                {"text": "ChatGPT Work."},
            ]
        ),
        italic_caption(style="bulleted"),
        italic_caption(blockQuote=True),
        italic_caption(indent=1),
        italic_caption(
            runs=[
                {"text": "Left: ChatGPT", "italic": True},
                {"text": " ", "attachmentMarker": True},
                {"text": "Work.", "italic": True},
            ]
        ),
    ],
    ids=[
        "extra-line-break",
        "boolean-line-break",
        "mixed-formatting",
        "list",
        "quote",
        "indent",
        "attachment",
    ],
)
def test_nonqualifying_following_paragraph_is_not_consumed(caption_block):
    url = "https://cdn.example.com/previews/not-consumed.png"

    result = render_template_export(
        StubStore(),
        [
            note(
                blocks=[rich_link_marker(), caption_block],
                attachments=[rich_link_attachment(url=url)],
                title="",
            )
        ],
        template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "followingItalicParagraph",
            }
        ),
    )

    assert f"![Preview image]({url})" in result["markdown"]
    assert "ChatGPT" in result["markdown"]
    assert "Work." in result["markdown"]


def test_caption_pairing_rejects_non_image_url_and_non_standalone_marker():
    options = {
        "richLinkImages": True,
        "richLinkImageCaption": "followingItalicParagraph",
    }
    non_image = render_template_export(
        StubStore(),
        [
            note(
                blocks=[rich_link_marker(), italic_caption()],
                attachments=[rich_link_attachment(url="https://example.com/article")],
                title="",
            )
        ],
        template(options=options),
    )["markdown"]
    inline_marker = rich_link_marker(
        text="Before \ufffc",
        runs=[
            {"text": "Before "},
            {
                "text": "[attachment]",
                "attachmentMarker": True,
                "attachmentIdentifier": "IMAGE-LINK",
                "attachmentUti": "public.url",
            },
        ],
    )
    embedded = render_template_export(
        StubStore(),
        [
            note(
                blocks=[inline_marker, italic_caption()],
                attachments=[rich_link_attachment()],
                title="",
            )
        ],
        template(options=options),
    )["markdown"]

    assert non_image.startswith("[Preview image](https://example.com/article)\n\n*")
    assert embedded.startswith("Before ![Preview image](https://cdn.example.com/image.png)\n\n*")
    assert "Left: ChatGPT Work." in non_image
    assert "Left: ChatGPT Work." in embedded


def test_omitted_rich_link_image_does_not_consume_caption():
    result = render_template_export(
        StubStore(),
        [
            note(
                blocks=[rich_link_marker(), italic_caption()],
                attachments=[rich_link_attachment()],
                title="",
            )
        ],
        template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "followingItalicParagraph",
            },
            rules={"attachment.url.image": {"mode": "omit"}},
        ),
    )

    assert result["markdown"] == "*Left: ChatGPT Work.*\n"


def test_multiple_caption_pairs_follow_marker_order_with_reversed_attachment_metadata():
    first_url = "https://cdn.example.com/first.png"
    second_url = "https://cdn.example.com/second.webp"
    first = rich_link_attachment("FIRST", first_url, title="First fallback")
    second = rich_link_attachment("SECOND", second_url, title="Second fallback")
    blocks = [
        rich_link_marker("FIRST"),
        italic_caption("First caption"),
        rich_link_marker("SECOND"),
        italic_caption("Second caption"),
    ]

    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[second, first], title="")],
        template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "followingItalicParagraph",
            }
        ),
    )

    assert result["markdown"] == (
        f"![First caption]({first_url})\n\n"
        f"![Second caption]({second_url})\n"
    )


def test_table_attachment_decodes_to_gfm_at_inline_position():
    attachment = {
        "id": 7,
        "identifier": "TABLE-ID",
        "kind": "table",
        "uti": "com.apple.notes.table",
    }
    blocks = [
        {
            "style": "body",
            "runs": [
                {"text": "Above\n"},
                {
                    "text": "[attachment]",
                    "attachmentIdentifier": "TABLE-ID",
                    "attachmentUti": "com.apple.notes.table",
                },
                {"text": "\nBelow"},
            ],
        }
    ]
    store = StubStore({7: encode_table([["Feature", "Status"], ["templates", "pass"]])})

    result = render_template_export(store, [note(blocks=blocks, attachments=[attachment])], template())

    assert "Above\n| Feature | Status |" in result["markdown"]
    assert "| templates | pass |\nBelow" in result["markdown"]
    assert result["markdown"].count("| Feature | Status |") == 1
    assert result["assets"] == []


def test_classic_and_paper_drawings_write_distinct_svg_assets(tmp_path, monkeypatch):
    classic = {"id": 8, "identifier": "DRAW", "kind": "drawing", "uti": "com.apple.drawing.2"}
    modern = {"id": 9, "identifier": "PAPER", "kind": "drawing", "uti": "com.apple.paper"}
    blocks = [
        {
            "style": "body",
            "runs": [
                {"text": "Classic: "},
                {"text": "[attachment]", "attachmentIdentifier": "DRAW", "attachmentUti": "com.apple.drawing.2"},
                {"text": " Paper: "},
                {"text": "[attachment]", "attachmentIdentifier": "PAPER", "attachmentUti": "com.apple.paper"},
            ],
        }
    ]
    store = StubStore({8: b"classic"})
    monkeypatch.setattr(
        template_render.pencilkit,
        "decode_blob",
        lambda _blob: {
            "strokes": [
                {
                    "color": {"red": 0, "green": 0, "blue": 0, "alpha": 1},
                    "width": 2,
                    "points": [{"x": 0, "y": 0}, {"x": 10, "y": 10}],
                }
            ]
        },
    )
    monkeypatch.setattr(template_render.paper, "decode_paper_attachment", lambda _store, _att: {"svg": "<svg id='paper'/>"})
    monkeypatch.setattr(template_render.paper, "paper_drawing_to_svg", lambda drawing: drawing["svg"])

    result = render_template_export(
        store,
        [note(blocks=blocks, attachments=[modern, classic])],
        template(),
        output_path=tmp_path / "drawings.md",
    )

    assert len(result["assets"]) == 2
    assert {Path(path).suffix for path in result["assets"]} == {".svg"}
    assert all(Path(path).read_text().startswith("<svg") for path in result["assets"])
    assert result["markdown"].count(".svg)") == 2
    assert result["markdown"].index("DRAW-") < result["markdown"].index("PAPER-")
    assert result["warnings"] == []


def test_generated_drawing_to_stdout_requires_assets_dir(monkeypatch):
    attachment = {"id": 9, "identifier": "PAPER", "kind": "drawing", "uti": "com.apple.paper"}
    monkeypatch.setattr(template_render.paper, "decode_paper_attachment", lambda _store, _att: {"svg": "<svg/>"})
    monkeypatch.setattr(template_render.paper, "paper_drawing_to_svg", lambda drawing: drawing["svg"])

    result = render_template_export(StubStore(), [note(blocks=[], attachments=[attachment])], template())

    assert result["assets"] == []
    assert result["warnings"][0]["code"] == "assets_dir_required"
    assert "PAPER" not in result["markdown"]


def test_render_sample_has_no_file_writes_and_exercises_blue_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = list(tmp_path.iterdir())
    value = template(
        inlineOrder=[
            "superscript",
            "subscript",
            "strikethrough",
            "underline",
            "italic",
            "bold",
            "color",
            "link",
            "highlight",
        ],
        rules={
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[info_box]",
                "after": "[/info_box]",
            }
        },
    )

    result = render_sample_template(value)

    assert list(tmp_path.iterdir()) == before
    assert "[info_box]**blue highlight**[/info_box]" in result["markdown"]
    assert "sample-assets/sample%20image.png" in result["markdown"]
    assert result["assets"] == []
    assert result["warnings"] == []


def test_render_sample_exercises_rich_link_image_caption_pairing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    result = render_sample_template(
        template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "followingItalicParagraph",
            },
            rules={
                "attachment.url.image": {
                    "mode": "pattern",
                    "value": "![{{caption}}]({{url}})",
                }
            },
        )
    )

    assert (
        "![A rich-link image caption]"
        "(https://example.com/template-preview.png?size=large#preview)"
    ) in result["markdown"]
    assert "*A rich-link image caption*" not in result["markdown"]
    assert result["markdown"].count("A rich-link image caption") == 1
    assert result["assets"] == []
    assert result["warnings"] == []


def test_repeated_content_placeholders_cannot_multiply_output_without_limit():
    # 20,000 characters, repeated 64 times by inline.bold and 64 times again by
    # block.body, would be 82 million characters. The renderer refuses first.
    text = "x" * 20_000
    blocks = [{"style": "body", "text": text, "runs": [{"text": text, "bold": True}]}]
    repeated = {"mode": "pattern", "value": "{{content}}" * 64}
    blowup = template(rules={"inline.bold": repeated, "block.body": repeated})

    with pytest.raises(ValueError, match="character limit"):
        render_template_export(StubStore(), [note(blocks=blocks)], blowup)
    # An ordinary repeat stays well inside the budget.
    small = [{"style": "body", "text": "hi", "runs": [{"text": "hi", "bold": True}]}]
    markdown = render_template_export(StubStore(), [note(blocks=small)], blowup)["markdown"]
    assert "hi" * 64 * 64 in markdown
