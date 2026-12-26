import gzip

import pytest

from notesctl import notes_proto
from notesctl.notes_proto import ATTACHMENT_CHAR, DecodedNote, decode_note
from tests.proto_builders import (
    build_attribute_run,
    build_color_message,
    build_note_store_proto,
    encode_bytes_field,
    encode_string_field,
)


@pytest.mark.parametrize("size", [0, 15, 16, 17])
def test_gzip_decode_enforces_exact_output_limit(monkeypatch, size):
    monkeypatch.setattr(notes_proto, "MAX_DECODED_BYTES", 16)
    payload = b"x" * size
    blob = gzip.compress(payload)
    if size > 16:
        with pytest.raises(ValueError, match="exceeds maximum decoded size"):
            notes_proto._safe_gunzip(blob)
    else:
        assert notes_proto._safe_gunzip(blob) == payload
        # All payload bytes can be decoded before the gzip trailer arrives.
        # The stream must still be complete before returning those bytes.
        with pytest.raises(ValueError, match="not a complete gzip stream"):
            notes_proto._safe_gunzip(blob[:-1])


def _gz(payload: bytes) -> bytes:
    return gzip.compress(payload)


def _body_block(text: str, **extra) -> dict:
    block = {
        "style": "body",
        "text": text,
        "lineBreaksBefore": 0,
        "alignment": "left",
        "indent": 0,
        "blockQuote": False,
        "runs": [{"text": text}],
    }
    block.update(extra)
    return block


def test_decode_empty_blob():
    note = decode_note(None)
    assert note == DecodedNote("", "", [], [], [], [], "", [])


def test_decode_empty_bytes():
    note = decode_note(b"")
    assert note.plain_text == ""
    assert note.blocks == []


def test_decode_plain_note_text():
    payload = build_note_store_proto("Hello\n\nWorld", [])
    note = decode_note(_gz(payload))
    assert note.text == "Hello\n\nWorld"
    assert note.plain_text == "Hello\n\nWorld"
    assert note.blocks == [
        _body_block("Hello"),
        _body_block("World", lineBreaksBefore=2),
    ]
    assert note.markdown == "Hello\n\nWorld"


def test_decode_simplified_document_shape():
    note_blob = encode_string_field(2, "Hello\n\nWorld")
    payload = encode_bytes_field(3, note_blob)
    note = decode_note(_gz(payload))
    assert note.plain_text == "Hello\n\nWorld"


def test_decode_top_level_field_two_only():
    payload = encode_string_field(2, "Welcome to NotesCTL\nSecond line")
    note = decode_note(_gz(payload))
    assert note.plain_text == "Welcome to NotesCTL\nSecond line"


def test_decode_title_heading_subheading_blocks():
    text = "Title\nHeading\nSubheading\nBody"
    runs = [
        build_attribute_run(6, style_type=0),   # "Title\n"
        build_attribute_run(8, style_type=1),   # "Heading\n"
        build_attribute_run(11, style_type=2),  # "Subheading\n"
        build_attribute_run(4, style_type=None),  # "Body"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    styles = [block["style"] for block in note.blocks]
    assert styles == ["title", "heading", "subheading", "body"]
    assert note.markdown.startswith("# Title")
    assert "## Heading" in note.markdown
    assert "### Subheading" in note.markdown
    assert "\n\nBody" in note.markdown


def test_decode_checklist_checked_and_unchecked():
    text = "Buy milk\nWalk dog"
    runs = [
        build_attribute_run(9, style_type=103, checklist_done=False),  # "Buy milk\n"
        build_attribute_run(8, style_type=103, checklist_done=True),     # "Walk dog"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    checklist_blocks = [block for block in note.blocks if block["style"] == "checklist"]
    assert len(checklist_blocks) == 2
    assert checklist_blocks[0]["style"] == "checklist"
    assert checklist_blocks[0]["text"] == "Buy milk"
    assert checklist_blocks[0]["checked"] is False
    assert checklist_blocks[1]["checked"] is True
    assert "- [ ] Buy milk" in note.markdown
    assert "- [x] Walk dog" in note.markdown


def test_decode_bulleted_and_numbered_lists():
    text = "One\nTwo\nFirst\nSecond"
    runs = [
        build_attribute_run(4, style_type=100),  # "One\n"
        build_attribute_run(4, style_type=100),  # "Two\n"
        build_attribute_run(6, style_type=102),  # "First\n"
        build_attribute_run(6, style_type=102),  # "Second"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert any(block["style"] == "bulleted" for block in note.blocks)
    assert any(block["style"] == "numbered" for block in note.blocks)
    assert "- One" in note.markdown
    assert "1. First" in note.markdown
    assert "2. Second" in note.markdown
  # consecutive list items stay adjacent (no blank line between One and Two)
    assert "- One\n- Two" in note.markdown


def test_paragraph_after_a_list_is_not_pulled_into_the_last_item():
    text = "Groceries\nMilk\nEggs\nRemember the coupons"
    runs = [
        build_attribute_run(len("Groceries\n"), style_type=0),
        build_attribute_run(len("Milk\n"), style_type=103, checklist_done=False),
        build_attribute_run(len("Eggs\n"), style_type=103, checklist_done=True),
        build_attribute_run(len("Remember the coupons")),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.markdown == "# Groceries\n- [ ] Milk\n- [x] Eggs\n\nRemember the coupons"


def test_nested_numbered_items_number_per_level_under_the_parent_text():
    # CommonMark nests an item only when it is indented to the parent's text
    # column: three spaces under "1. ", two under "- ".
    items = [
        ("Step one", 102, 0),
        ("Detail a", 102, 1),
        ("Detail b", 102, 1),
        ("Step two", 102, 0),
        ("Aside", 100, 1),
        ("Step three", 102, 0),
    ]
    text = "\n".join(item for item, _, _ in items)
    runs = [
        build_attribute_run(len(item) + (index < len(items) - 1), style_type=style, indent=indent)
        for index, (item, style, indent) in enumerate(items)
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.markdown == (
        "1. Step one\n   1. Detail a\n   2. Detail b\n2. Step two\n   - Aside\n3. Step three"
    )


def test_decode_bold_and_italic_markdown():
    text = "bold italic"
    runs = [
        build_attribute_run(4, bold=True),
        build_attribute_run(1, style_type=None),
        build_attribute_run(6, italic=True),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert "**bold**" in note.markdown
    assert "*italic*" in note.markdown


def test_emphasis_markers_wrap_the_run_core_not_its_edge_whitespace():
    # CommonMark prints "**Deadline: **Friday" literally: a closing "**" may
    # not follow whitespace.
    text = "Deadline: Friday at noon"
    runs = [
        build_attribute_run(len("Deadline: "), bold=True),
        build_attribute_run(len("Friday at noon")),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.markdown == "**Deadline:** Friday at noon"

    # A formatted run of only whitespace gets no markers at all.
    runs = [build_attribute_run(3), build_attribute_run(1, italic=True), build_attribute_run(3)]
    note = decode_note(_gz(build_note_store_proto("one two", runs)))
    assert note.markdown == "one two"


def test_decode_link_run():
    text = "Visit Apple"
    runs = [build_attribute_run(len(text), link="https://apple.com")]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.links == [{"url": "https://apple.com", "text": "Visit Apple"}]
    assert note.markdown == "[Visit Apple](https://apple.com)"


def test_link_split_across_formatting_runs_is_one_link():
    url = "https://www.macstories.net/stories/ios-26-review/"
    text = "Read the iOS 26 review today"
    runs = [
        build_attribute_run(len("Read the ")),
        build_attribute_run(len("iOS 26"), link=url, bold=True),
        build_attribute_run(len(" review"), link=url),
        build_attribute_run(len(" today")),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    # Bold covers only part of the link, so the merged link is not bold.
    assert note.links == [{"url": url, "text": "iOS 26 review"}]
    assert note.markdown == f"Read the [**iOS 26** review]({url}) today"

    # The same target in the next paragraph is a separate link.
    runs = [build_attribute_run(len("Apple\n"), link=url), build_attribute_run(len("Apple"), link=url)]
    note = decode_note(_gz(build_note_store_proto("Apple\nApple", runs)))
    assert [link["text"].strip() for link in note.links] == ["Apple", "Apple"]


def test_decode_inline_attachment_marker():
    attachment_id = "44444444-4444-4444-8444-444444444444"
    uti = "public.jpeg"
    text = f"Photo {ATTACHMENT_CHAR} here"
    runs = [
        build_attribute_run(6, style_type=None),
        build_attribute_run(1, attachment_id=attachment_id, attachment_uti=uti),
        build_attribute_run(5, style_type=None),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.plain_text == "Photo [attachment] here"
    assert note.attachment_identifiers == [attachment_id]
    assert note.utis == [uti]
    assert "[attachment]" in note.markdown
    attachment_run = note.blocks[0]["runs"][1]
    assert attachment_run["attachmentMarker"] is True
    assert attachment_run["attachmentIdentifier"] == attachment_id
    assert attachment_run["attachmentUti"] == uti


@pytest.mark.parametrize(("separator", "expected_breaks"), [("\n", 1), ("\n\n", 2)])
def test_decode_preserves_line_breaks_before_italic_caption(separator, expected_breaks):
    attachment_id = "44444444-4444-4444-8444-444444444444"
    uti = "public.url"
    caption = "Left: ChatGPT Work."
    text = f"{ATTACHMENT_CHAR}{separator}{caption}"
    runs = [
        build_attribute_run(1, attachment_id=attachment_id, attachment_uti=uti),
        build_attribute_run(len(separator)),
        build_attribute_run(len(caption), italic=True),
    ]

    note = decode_note(_gz(build_note_store_proto(text, runs)))

    assert [block["lineBreaksBefore"] for block in note.blocks] == [0, expected_breaks]
    assert note.blocks[0]["runs"][0]["attachmentIdentifier"] == attachment_id
    assert note.blocks[1]["text"] == caption
    assert "".join(run["text"] for run in note.blocks[1]["runs"]) == caption
    assert all(run.get("italic") is True for run in note.blocks[1]["runs"])


def test_decode_preserves_blank_line_count_across_attribute_run_boundary():
    attachment_id = "44444444-4444-4444-8444-444444444444"
    uti = "public.url"
    caption = "Left: ChatGPT Work."
    text = f"{ATTACHMENT_CHAR}\n\n{caption}"
    runs = [
        build_attribute_run(1, attachment_id=attachment_id, attachment_uti=uti),
        build_attribute_run(1),
        # The second newline inherits the following italic paragraph's run.
        build_attribute_run(1 + len(caption), italic=True),
    ]

    note = decode_note(_gz(build_note_store_proto(text, runs)))

    assert [block["lineBreaksBefore"] for block in note.blocks] == [0, 2]
    assert note.blocks[1]["text"] == caption
    assert "".join(run["text"] for run in note.blocks[1]["runs"]) == caption
    assert all(run.get("italic") is True for run in note.blocks[1]["runs"])


def test_first_emitted_block_has_zero_line_breaks_before_after_leading_blank_lines():
    note = decode_note(_gz(build_note_store_proto("\n\nCaption", [])))

    assert len(note.blocks) == 1
    assert note.blocks[0]["text"] == "Caption"
    assert note.blocks[0]["lineBreaksBefore"] == 0


def test_decode_filters_uuid_only_text():
    payload = encode_string_field(2, "44444444-4444-4444-8444-444444444444")
    note = decode_note(_gz(payload))
    assert note.plain_text == ""


def test_decode_raw_non_gzipped_payload():
    payload = build_note_store_proto("Raw body", [])
    note = decode_note(payload)
    assert note.plain_text == "Raw body"


def test_decode_invalid_bytes_returns_empty():
    note = decode_note(b"\xff\xfe\xfd")
    assert note.plain_text == ""
    assert note.blocks == []


def test_decode_dashed_list_style():
    text = "Dash item"
    runs = [build_attribute_run(len(text), style_type=101)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["style"] == "dashed"
    assert note.markdown == "- Dash item"


def test_decode_strikethrough_markdown():
    text = "removed"
    runs = [build_attribute_run(len(text), strikethrough=True)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.markdown == "~~removed~~"


def test_decode_metadata_strings_via_protobuf_text_shape():
    attachment_id = "44444444-4444-4444-8444-444444444444"
    uti = "public.jpeg"
    text = "Visible title\n\nVisible body"
    runs = [
        build_attribute_run(13, style_type=0),
        build_attribute_run(1, style_type=None),
        build_attribute_run(12, style_type=None),
        build_attribute_run(1, attachment_id=attachment_id, attachment_uti=uti),
        build_attribute_run(len("Visible body"), style_type=None),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.plain_text == text
    assert note.attachment_identifiers == [attachment_id]
    assert note.utis == [uti]


def test_decode_note_never_raises():
    for blob in [None, b"", b"bad", _gz(b"also-bad")]:
        note = decode_note(blob)
        assert isinstance(note, DecodedNote)


@pytest.mark.parametrize(
    ("highlight_code", "name"),
    [
        (1, "Purple"),
        (2, "Pink"),
        (3, "Orange"),
        (4, "Mint"),
        (5, "Blue"),
    ],
)
def test_decode_highlight_colors(highlight_code, name):
    text = "highlighted"
    runs = [build_attribute_run(len(text), highlight=highlight_code)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    block_run = note.blocks[0]["runs"][0]
    assert block_run["highlight"] == name
    assert note.markdown == f"=={text}=="


def test_decode_custom_text_color_hex():
    text = "red text"
    color = build_color_message(red=1.0, green=0.0, blue=0.0)
    runs = [build_attribute_run(len(text), color=color)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["runs"][0]["color"] == "#FF0000"


def test_decode_custom_text_color_rgba():
    text = "semi"
    color = build_color_message(red=0.5, green=0.25, blue=0.75, alpha=0.5)
    runs = [build_attribute_run(len(text), color=color)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["runs"][0]["color"] == {
        "red": 128,
        "green": 64,
        "blue": 191,
        "alpha": 0.5,
    }


def test_decode_superscript():
    text = "E=mc2"
    runs = [
        build_attribute_run(4, style_type=None),
        build_attribute_run(1, superscript=1),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["runs"][1]["superscript"] == 1
    assert "<sup>2</sup>" in note.markdown


def test_decode_subscript_signed_varint():
    text = "H2O"
    runs = [
        build_attribute_run(1, style_type=None),
        build_attribute_run(1, superscript=-1),
        build_attribute_run(1, style_type=None),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["runs"][1]["superscript"] == -1
    assert "<sub>2</sub>" in note.markdown


@pytest.mark.parametrize(
    ("alignment_code", "name"),
    [(0, "left"), (1, "center"), (2, "right"), (3, "justify")],
)
def test_decode_paragraph_alignment(alignment_code, name):
    text = "aligned"
    runs = [build_attribute_run(len(text), alignment=alignment_code)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["alignment"] == name


def test_decode_divider_inline_attachment_renders_markdown_rule():
    # A paragraph that is exactly one dividerline inline-attachment glyph is
    # Notes' native divider; it renders as a horizontal rule, not the generic
    # "[attachment]" marker.
    text = "above\n￼\nbelow"
    runs = [
        build_attribute_run(6, style_type=3),
        build_attribute_run(
            2,
            style_type=3,
            attachment_id="DIV-1",
            attachment_uti="com.apple.notes.inlinetextattachment.dividerline",
        ),
        build_attribute_run(5, style_type=3),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.markdown == "above\n\n---\n\nbelow"
    assert note.token_runs and note.token_runs[0]["uti"].endswith("dividerline")


def test_decode_paragraph_indent():
    text = "nested"
    runs = [build_attribute_run(len(text), style_type=100, indent=2)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["indent"] == 2
    assert note.markdown == "  - nested"  # four spaces with no item above would make it code


def test_indented_body_paragraph_does_not_render_as_code():
    # Four leading spaces make an indented code block, so a twice-indented
    # body paragraph rendered as code instead of prose.
    text = "Para\nindented **twice**"
    runs = [
        build_attribute_run(5, style_type=3),
        build_attribute_run(18, style_type=3, indent=2),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[1]["indent"] == 2
    assert note.markdown == "Para\n\n  indented **twice**"


def test_decode_block_quote():
    text = "quoted line"
    runs = [build_attribute_run(len(text), block_quote=True)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["blockQuote"] is True
    assert note.markdown == "> quoted line"


def test_bare_terminator_run_does_not_clobber_block_quote():
    # Writers that style only paragraph text (older notesctl among them) leave
    # each "\n" in a bare run with no paragraph-style message. Paragraph state
    # comes from the run that STARTS a paragraph; a terminator arriving
    # mid-paragraph must not reset blockQuote (or alignment/indent) before the
    # line flushes.
    text = "quoted line\nafter"
    runs = [
        build_attribute_run(11, style_type=3, block_quote=True),
        build_attribute_run(1),
        build_attribute_run(5, style_type=3),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["blockQuote"]) for b in note.blocks] == [
        ("body", True),
        ("body", False),
    ]
    assert note.markdown.startswith("> quoted line")


def test_styled_terminator_run_keeps_canonical_quote_shape():
    # Notes.app styles the terminator with its paragraph: one run covers
    # "quoted line\n". The following plain-body paragraph still resets state.
    text = "quoted line\nafter"
    runs = [
        build_attribute_run(12, style_type=3, block_quote=True),
        build_attribute_run(5, style_type=3),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["blockQuote"]) for b in note.blocks] == [
        ("body", True),
        ("body", False),
    ]


def test_styled_foreign_terminator_does_not_clobber_block_quote():
    # After a block-level edit, the terminator of a replaced paragraph can be
    # the FOLLOWING paragraph's styled plain-body newline. Styled or not, a
    # run arriving mid-paragraph says nothing about the paragraph it closes.
    text = "EDITQ\nTAIL"
    runs = [
        build_attribute_run(5, style_type=3, block_quote=True),
        build_attribute_run(1, style_type=3),
        build_attribute_run(4, style_type=3),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["blockQuote"]) for b in note.blocks] == [
        ("body", True),
        ("body", False),
    ]


def test_bare_terminator_run_still_flushes_style_change():
    # The hardening only drops the state clobber; a heading followed by a bare
    # "\n" run must still close on the style change exactly as before.
    text = "Head\nbody"
    runs = [
        build_attribute_run(4, style_type=1),
        build_attribute_run(1),
        build_attribute_run(4, style_type=3),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["text"]) for b in note.blocks] == [
        ("heading", "Head"),
        ("body", "body"),
    ]


def test_token_chip_without_paragraph_style_does_not_split_its_paragraph():
    # A hashtag, mention, or link chip glyph carries no paragraph style. A
    # checklist item or heading that holds one is still one paragraph.
    token_id = "A1B2C3D4-E5F6-7890-ABCD-EF1234567890"
    uti = "com.apple.notes.inlinetextattachment.hashtag"
    text = f"{ATTACHMENT_CHAR} Plan\nBuy {ATTACHMENT_CHAR} milk\n"
    runs = [
        build_attribute_run(1, attachment_id=token_id, attachment_uti=uti),
        build_attribute_run(6, style_type=1),
        build_attribute_run(4, style_type=103, checklist_done=False),
        build_attribute_run(1, attachment_id=token_id, attachment_uti=uti),
        build_attribute_run(6, style_type=103, checklist_done=False),
    ]
    note = decode_note(
        _gz(build_note_store_proto(text, runs)),
        token_labels={token_id.casefold(): "#groceries"},
    )
    assert [(b["style"], b["text"]) for b in note.blocks] == [
        ("heading", "#groceries Plan"),
        ("checklist", "Buy #groceries milk"),
    ]
    assert note.markdown == "## #groceries Plan\n- [ ] Buy #groceries milk"


def test_foreign_styled_terminator_adds_no_empty_list_row():
    # A body paragraph closed by the next checklist item's styled newline is
    # still one body paragraph, not a body line plus an empty checklist row.
    text = "Intro\nBuy milk"
    runs = [
        build_attribute_run(5, style_type=3),
        build_attribute_run(9, style_type=103, checklist_done=False),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["text"]) for b in note.blocks] == [
        ("body", "Intro"),
        ("checklist", "Buy milk"),
    ]
    assert note.markdown == "Intro\n- [ ] Buy milk"


def test_decode_font_name_and_size():
    text = "styled"
    runs = [build_attribute_run(len(text), font_name="Helvetica Neue", font_size=14.0)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    run_info = note.blocks[0]["runs"][0]
    assert run_info["fontName"] == "Helvetica Neue"
    assert run_info["fontSize"] == 14.0


def test_decode_monospaced_code_fence():
    text = "let x = 1"
    runs = [build_attribute_run(len(text), style_type=4)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.blocks[0]["style"] == "monospaced"
    assert note.markdown == "```\nlet x = 1\n```"


def test_code_block_renders_links_and_bold_as_literal_code():
    # Notes links a typed URL even in monospaced text; the fence must hold the
    # code as written, not Markdown link or bold syntax.
    text = "curl https://example.com/api\nlet x = 1"
    runs = [
        build_attribute_run(5, style_type=4),
        build_attribute_run(23, style_type=4, link="https://example.com/api"),
        build_attribute_run(5, style_type=4),
        build_attribute_run(1, style_type=4, bold=True),
        build_attribute_run(4, style_type=4),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.markdown == "```\ncurl https://example.com/api\nlet x = 1\n```"


def test_consecutive_monospaced_lines_render_as_one_code_fence():
    text = "def f():\n    return 1\nprint(f())"
    runs = [
        build_attribute_run(len("def f():\n"), style_type=4),
        build_attribute_run(len("    return 1\n"), style_type=4),
        build_attribute_run(len("print(f())"), style_type=4),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert len(note.blocks) == 3  # one decoded paragraph per line, as stored
    assert note.markdown == "```\ndef f():\n    return 1\nprint(f())\n```"


def test_code_blocks_split_on_a_body_blank_line_and_fence_outgrows_backticks():
    # An empty monospaced line belongs to its code block; an empty body line
    # separates two code blocks.
    text = "a\n\nb\n\necho ```"
    runs = [
        build_attribute_run(len("a\n\nb\n"), style_type=4),
        build_attribute_run(len("\n")),
        build_attribute_run(len("echo ```"), style_type=4),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.markdown == "```\na\n\nb\n```\n\n````\necho ```\n````"


def test_decode_combined_bold_strike_underline_link():
    text = "combo"
    runs = [
        build_attribute_run(
            len(text),
            bold=True,
            strikethrough=True,
            underlined=True,
            link="https://example.com",
        )
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    md = note.markdown
    assert "**" in md
    assert "~~" in md
    assert "<u>" in md
    assert "](https://example.com)" in md
    link = note.links[0]
    assert link["bold"] is True
    assert link["strikethrough"] is True
    assert link["underlined"] is True


def test_markdown_blank_line_between_paragraphs():
    text = "First para\n\nSecond para"
    note = decode_note(_gz(build_note_store_proto(text, [])))
    assert note.markdown == "First para\n\nSecond para"


@pytest.mark.parametrize(
    ("text", "markdown"),
    [
        ("Alpha\n\n\nBeta", "Alpha\n\n\nBeta"),
        ("Alpha\nBeta", "Alpha\n\nBeta"),  # Markdown would join them into one paragraph
        ("Alpha\n  \nBeta", "Alpha\n\nBeta"),  # a line of spaces
        ("Alpha\n\n- one\n- two\n\n\nBeta", "Alpha\n\n- one\n- two\n\n\nBeta"),
        ("Alpha\n- one\n- two\nBeta", "Alpha\n- one\n- two\n\nBeta"),
    ],
)
def test_markdown_keeps_the_blank_lines_in_the_note(text, markdown):
    # A line that starts with "- " here is a bulleted paragraph in the note.
    lines = text.splitlines(keepends=True)
    runs = [
        build_attribute_run(len(line.removeprefix("- ")), style_type=100 if line.startswith("- ") else None)
        for line in lines
    ]
    stored = "".join(line.removeprefix("- ") for line in lines)
    assert decode_note(_gz(build_note_store_proto(stored, runs))).markdown == markdown


def test_empty_styled_lines_do_not_inflate_the_next_line_break_count():
    # Blank lines inside code share one run with the code around them.
    text = "a\n\n\nb"
    note = decode_note(_gz(build_note_store_proto(text, [build_attribute_run(len(text), style_type=4)])))
    assert [(block["text"], block["lineBreaksBefore"]) for block in note.blocks] == [("a", 0), ("", 1), ("", 1), ("b", 1)]


def test_markdown_blank_line_after_heading_before_body():
    text = "Heading\nBody text"
    runs = [
        build_attribute_run(8, style_type=1),
        build_attribute_run(len("Body text"), style_type=None),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert "## Heading\n\nBody text" in note.markdown


def test_normalize_line_endings_crlf():
    payload = build_note_store_proto("Line one\r\nLine two", [])
    note = decode_note(_gz(payload))
    assert "\r" not in note.text
    assert note.text == "Line one\nLine two"


def test_normalize_line_endings_unicode_separators():
    payload = build_note_store_proto("A\u2028B\u2029C", [])
    note = decode_note(_gz(payload))
    assert note.text == "A\nB\nC"


def test_a_soft_line_break_stays_inside_its_row():
    # Shift-Return, as Notes stores it: U+2028 in a run of its own, one checkbox.
    def item(text, done=False):
        return build_attribute_run(len(text), style_type=103, checklist_done=done)

    parts = [("Milk", True), ("\u2028", True), ("whole", True), ("\n", True), ("Eggs", False), ("\n", False)]
    text = "".join(part for part, _ in parts) + "Body\u2028text\n" + "Head\u2028line\n"
    runs = [item(part, done) for part, done in parts]
    runs += [build_attribute_run(len("Body\u2028text\n"), style_type=3), build_attribute_run(len("Head\u2028line\n"), style_type=1)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))

    assert [(b["style"], b["text"], b.get("checked")) for b in note.blocks] == [
        ("checklist", "Milk\nwhole", True),
        ("checklist", "Eggs", False),
        ("body", "Body\ntext", None),
        ("heading", "Head\nline", None),
    ]
    assert [run["text"] for run in note.blocks[0]["runs"]] == ["Milk", "\n", "whole"]
    assert note.text == "Milk\nwhole\nEggs\nBody\ntext\nHead\nline\n"
    assert note.markdown == "- [x] Milk  \n  whole\n- [ ] Eggs\n\nBody  \ntext\n\n## Head line"


def test_crlf_does_not_shift_later_attribute_runs():
    url = "https://example.com/docs"
    text = "Line one\r\nRead the docs"
    runs = [build_attribute_run(len("Line one\r\nRead the ")), build_attribute_run(len("docs"), link=url)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.text == "Line one\nRead the docs"
    assert note.links == [{"url": url, "text": "docs"}]
    assert note.markdown == f"Line one\n\nRead the [docs]({url})"

    # A CRLF split across two runs is still one line break.
    text = "Title\r\nRead the docs"
    runs = [
        build_attribute_run(len("Title\r"), style_type=1),
        build_attribute_run(len("\nRead the ")),
        build_attribute_run(len("docs"), link=url),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.text == "Title\nRead the docs"
    assert note.links == [{"url": url, "text": "docs"}]
    assert note.markdown == f"## Title\n\nRead the [docs]({url})"


def test_decode_token_runs_hashtag():
    token_id = "A1B2C3D4-E5F6-7890-ABCD-EF1234567890"
    uti = "com.apple.notes.inlinetextattachment.hashtag"
    text = f"Tagged {ATTACHMENT_CHAR} note"
    runs = [
        build_attribute_run(7, style_type=None),
        build_attribute_run(1, attachment_id=token_id, attachment_uti=uti),
        build_attribute_run(5, style_type=None),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.token_runs == [
        {"offset": 7, "uti": uti, "identifier": token_id},
    ]


def test_decode_note_token_labels_replace_the_attachment_marker():
    token_id = "A1B2C3D4-E5F6-7890-ABCD-EF1234567890"
    uti = "com.apple.notes.inlinetextattachment.hashtag"
    text = f"Tagged {ATTACHMENT_CHAR} note"
    runs = [
        build_attribute_run(7, style_type=None),
        build_attribute_run(1, attachment_id=token_id, attachment_uti=uti),
        build_attribute_run(5, style_type=None),
    ]
    blob = _gz(build_note_store_proto(text, runs))
    unlabeled = decode_note(blob)
    assert unlabeled.blocks[0]["text"] == f"Tagged {ATTACHMENT_CHAR} note"
    assert unlabeled.markdown == "Tagged [attachment] note"
    labeled = decode_note(blob, token_labels={token_id.casefold(): "#notesctl"})
    assert labeled.blocks[0]["text"] == "Tagged #notesctl note"
    assert labeled.markdown == "Tagged #notesctl note"
    marker = labeled.blocks[0]["runs"][1]
    assert marker == {
        "text": "#notesctl",
        "attachmentMarker": True,
        "attachmentIdentifier": token_id,
        "attachmentUti": uti,
    }
    # A paragraph that starts with a tag label must not read as a Markdown heading.
    leading = decode_note(
        _gz(build_note_store_proto(f"{ATTACHMENT_CHAR} first", [
            build_attribute_run(1, attachment_id=token_id, attachment_uti=uti),
            build_attribute_run(6, style_type=None),
        ])),
        token_labels={token_id.casefold(): "#notesctl"},
    )
    assert leading.blocks[0]["text"] == "#notesctl first"
    assert leading.markdown == "\\#notesctl first"
    # Labels are keyed by identifier: an unknown identifier keeps the marker.
    other = decode_note(blob, token_labels={"unrelated": "#x"})
    assert other.markdown == "Tagged [attachment] note"


def test_decode_token_runs_mention():
    token_id = "B2C3D4E5-F6A7-8901-BCDE-F12345678901"
    uti = "com.apple.notes.inlinetextattachment.mention"
    text = ATTACHMENT_CHAR
    runs = [build_attribute_run(1, attachment_id=token_id, attachment_uti=uti)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.token_runs[0]["offset"] == 0
    assert note.token_runs[0]["uti"] == uti


def test_decode_token_runs_link_uti():
    token_id = "C3D4E5F6-A7B8-9012-CDEF-123456789012"
    uti = "com.apple.notes.inlinetextattachment.link"
    text = f"See {ATTACHMENT_CHAR}"
    runs = [
        build_attribute_run(4, style_type=None),
        build_attribute_run(1, attachment_id=token_id, attachment_uti=uti),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert len(note.token_runs) == 1
    assert note.token_runs[0]["identifier"] == token_id


def test_decode_link_with_highlight_metadata():
    text = "link"
    runs = [build_attribute_run(len(text), link="https://a.test", highlight=3)]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.links[0]["highlight"] == "Orange"
    assert "[==link==](https://a.test)" in note.markdown


# ── UTF-16 attribute-run lengths (emoji offsets) ─────────────────────────────
#
# Apple Notes attribute-run lengths come from NSAttributedString, whose NSRange
# counts UTF-16 code units: a non-BMP character (emoji) is 2 units but one
# Python character. Slicing the decoded str by raw lengths shifted every
# paragraph style by one character per preceding emoji — a compose-created
# note titled "Emoji 🤸 offset test" decoded as [title][body:"S"]
# [heading:"ummary"][body:"A"][bulleted:"ndrew test line"].


def test_utf16_length_counts_code_units():
    from notesctl.notes_proto import utf16_length

    assert utf16_length("") == 0
    assert utf16_length("abc") == 3
    assert utf16_length("🤸") == 2
    assert utf16_length("a🤸b🤸") == 6
    # BMP non-ASCII stays 1 unit.
    assert utf16_length("café 日本語") == 8


def test_advance_utf16_clamps_and_never_splits_a_character():
    from notesctl.notes_proto import advance_utf16

    text = "a🤸b"
    assert advance_utf16(text, 0, 1) == 1
    assert advance_utf16(text, 1, 2) == 2  # the emoji consumes 2 units
    # A length ending inside the surrogate pair consumes the whole emoji.
    assert advance_utf16(text, 1, 1) == 2
    # Clamped at the end of the text.
    assert advance_utf16(text, 0, 99) == 3


def test_decode_emoji_title_does_not_shift_following_blocks():
    # Store-convention runs for the verified live repro: NotesShared writes
    # UTF-16 lengths, with each newline in its own unstyled run.
    title = "Emoji 🤸 offset test"  # 19 characters, 20 UTF-16 units
    text = f"{title}\nSummary\nSample test line"
    runs = [
        build_attribute_run(20, style_type=0),    # title (UTF-16 units)
        build_attribute_run(1, style_type=None),  # "\n"
        build_attribute_run(7, style_type=1),     # "Summary"
        build_attribute_run(1, style_type=None),  # "\n"
        build_attribute_run(16, style_type=100),  # "Sample test line"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["text"]) for b in note.blocks] == [
        ("title", title),
        ("heading", "Summary"),
        ("bulleted", "Sample test line"),
    ]


def test_decode_multiple_emoji_shift_by_total_surrogate_count():
    # Two emoji in the title and one in the body: every later boundary must
    # absorb 2 extra units from the title and 2 more inside the body run.
    title = "🤸 and 🎉"  # 7 characters, 9 UTF-16 units
    body = "body 🤸 tail"
    text = f"{title}\n{body}\nEnd"
    runs = [
        build_attribute_run(10, style_type=0),      # title + "\n"
        build_attribute_run(13, style_type=None),   # body + "\n" (12 chars)
        build_attribute_run(3, style_type=2),       # "End"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["text"]) for b in note.blocks] == [
        ("title", title),
        ("body", body),
        ("subheading", "End"),
    ]


def test_decode_emoji_before_bold_run_keeps_inline_ranges():
    # Inline styling after an emoji: the bold run must cover exactly "bold",
    # not a window shifted into the neighbouring text.
    text = "pre 🤸 bold tail"
    runs = [
        build_attribute_run(7, style_type=None),               # "pre 🤸 " (6 chars)
        build_attribute_run(4, style_type=None, bold=True),    # "bold"
        build_attribute_run(5, style_type=None),               # " tail"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    bold = [r for b in note.blocks for r in b.get("runs", []) if r.get("bold")]
    assert [r["text"] for r in bold] == ["bold"]
    assert "**bold**" in note.markdown


def test_decode_emoji_before_link_slices_link_text():
    text = "🤸 click here now"
    runs = [
        build_attribute_run(3, style_type=None),                          # "🤸 "
        build_attribute_run(10, style_type=None, link="https://a.test"),  # "click here"
        build_attribute_run(4, style_type=None),                          # " now"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert note.links == [{"url": "https://a.test", "text": "click here"}]


def test_decode_emoji_before_checklist_keeps_done_bits():
    text = "List 🤸\nfirst\nsecond"
    runs = [
        build_attribute_run(8, style_type=0),                          # "List 🤸\n"
        build_attribute_run(6, style_type=103, checklist_done=True),   # "first\n"
        build_attribute_run(6, style_type=103, checklist_done=False),  # "second"
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    assert [(b["style"], b["text"], b.get("checked")) for b in note.blocks] == [
        ("title", "List 🤸", None),
        ("checklist", "first", True),
        ("checklist", "second", False),
    ]


def test_decode_emoji_before_token_run_reports_str_offset():
    token_id = "D4E5F6A7-B8C9-0123-DEF0-234567890123"
    uti = "com.apple.notes.inlinetextattachment.hashtag"
    text = f"🤸 tag {ATTACHMENT_CHAR}"
    runs = [
        build_attribute_run(7, style_type=None),  # "🤸 tag " (6 chars, 7 units)
        build_attribute_run(1, attachment_id=token_id, attachment_uti=uti),
    ]
    note = decode_note(_gz(build_note_store_proto(text, runs)))
    # The reported offset indexes the Python str, so the marker is exactly there.
    assert len(note.token_runs) == 1
    offset = note.token_runs[0]["offset"]
    assert text[offset] == ATTACHMENT_CHAR


def test_nan_colour_is_ignored_instead_of_hiding_the_note():
    nan = float("nan")
    run = build_attribute_run(5, color=build_color_message(red=nan, green=0.5, blue=nan))

    note = decode_note(_gz(build_note_store_proto("hello", [run])))

    assert note.text == "hello"
    assert not note.decode_failed


def _lines(*lines: tuple) -> list[dict]:
    """Blocks from (style, text, extras...); a blank string is a blank line."""
    blocks, breaks = [], 0
    for line in lines:
        style, text, extra = line if len(line) == 3 else (*line, {})
        if style == "blank":
            breaks += 1
            continue
        blocks.append(_body_block(text, style=style, lineBreaksBefore=breaks if blocks else 0, **extra))
        breaks = 1
    return blocks


BLANK = ("blank", "")


@pytest.mark.parametrize(
    ("lines", "markdown"),
    [
        # Markdown joins two lists of one kind unless the marker changes.
        ([("bulleted", "a"), BLANK, ("bulleted", "b"), BLANK, ("bulleted", "c")], "- a\n\n* b\n\n- c"),
        ([("numbered", "a"), ("numbered", "b"), BLANK, ("numbered", "c")], "1. a\n2. b\n\n1) c"),
        ([("numbered", "a", {"listStart": 4}), ("numbered", "b")], "4. a\n5. b"),
        # Levels skipped by the note stay lists: four spaces would be code.
        ([("body", "x"), ("bulleted", "deep", {"indent": 2})], "x\n  - deep"),
        ([("bulleted", "  a"), ("bulleted", "b", {"indent": 1})], "- a\n  - b"),
        # A quote with a blank line inside stays one quote.
        (
            [("body", "q", {"blockQuote": True}), BLANK, ("body", "r", {"blockQuote": True, "quoteContinues": True})],
            "> q\n>\n> r",
        ),
        ([("body", "x"), ("heading", ""), ("body", "y")], "x\n\ny"),
        ([("body", "\tx"), ("body", "      y")], "  x\n\n  y"),
        ([("body", "x"), BLANK, ("body", "\u2e3b"), ("body", "y")], "x\n\n---\n\ny"),
    ],
)
def test_markdown_keeps_lists_quotes_and_indents(lines, markdown):
    assert notes_proto._render_markdown_blocks(_lines(*lines)) == markdown


@pytest.mark.parametrize(
    ("runs", "markdown"),
    [
        ([("Note:", "bold"), ("text", "")], "**Note**:text"),
        ([("Note:", "bold"), (" text", "")], "**Note:** text"),
        ([("so", ""), (", yes", "bold")], "so, **yes**"),
        # Formats that touch share the marks they have in common.
        ([("now ", "bold"), ("$5", "bold strikethrough"), (", $3", "bold")], "**now** **~~$5~~, $3**"),
        ([("1", "bold"), ("st", "bold superscript"), (" place", "")], "**1<sup>st</sup>** place"),
        ([("a", "bold"), ("b", "bold color")], "**ab**"),
        # Marks next to a letter go around the words, tags around the marks.
        ([("un", ""), ("real", "bold underlined")], "un<u>**real**</u>"),
        ([("x ", ""), ("real", "bold underlined")], "x **<u>real</u>**"),
    ],
)
def test_inline_marks_still_work_next_to_letters_and_each_other(runs, markdown):
    values = {"superscript": 1, "color": "#FF0000"}
    formatted = [{"text": text, **{name: values.get(name, True) for name in names.split()}} for text, names in runs]
    block = _body_block("".join(text for text, _names in runs), runs=formatted)
    assert notes_proto._render_markdown_blocks([block]) == markdown
