"""Regression tests for bounded expansion of untrusted Notes data."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from notesctl import table_decode
from notesctl.html_export import render_note_html
from notesctl.notes_proto import (
    MAX_NOTE_LINES,
    MAX_PARAGRAPH_INDENT,
    bounded_paragraph_indent,
    decode_note,
)
from tests import proto_builders
from tests.proto_builders import (
    build_attribute_run,
    build_note_store_proto,
    encode_bytes_field,
    encode_string_field,
)
from notesctl.table_decode import decode_table, table_to_markdown
from tests.proto_builders import encode_table
from notesctl.template_render import render_template_export


ROOT = Path(__file__).parents[1]


class _Store:
    def attachment_mergeable_data(self, reference):
        return None


def test_decoded_paragraph_indent_is_capped_before_markdown_expansion():
    text = "nested"
    payload = build_note_store_proto(
        text,
        [build_attribute_run(len(text), style_type=100, indent=100_000_000)],
    )

    note = decode_note(gzip.compress(payload))

    assert note.blocks[0]["indent"] == MAX_PARAGRAPH_INDENT
    assert note.markdown == "  - nested"  # deeper, with no row above, Markdown reads it as code


@pytest.mark.parametrize("value", [-1, None, True, "100", 1.5])
def test_non_positive_or_non_integer_indent_is_zero(value):
    assert bounded_paragraph_indent(value) == 0


def test_template_and_html_renderers_cap_external_block_indent():
    block = {"style": "body", "type": "body", "text": "Body", "indent": 100_000_000}
    list_block = {"style": "bulleted", "type": "bulleted", "text": "Item", "indent": 100_000_000}
    note = {
        "id": 1,
        "identifier": "NOTE-1",
        "title": "Example",
        "folder": "Notes",
        "account": "iCloud",
        "created": "2026-07-14T00:00:00Z",
        "modified": "2026-07-14T00:00:00Z",
        "tags": [],
        "blocks": [block, list_block],
        "attachments": [],
        "tokenRuns": [],
    }
    template = {"schemaVersion": 1, "name": "limits", "extends": "standard-markdown"}

    markdown = render_template_export(_Store(), [note], template)["markdown"]
    html = render_note_html(note)

    # Outside a list, and for a list's first row, every indent level renders as
    # one: four leading spaces would start an indented code block.
    assert "\n\n  Body\n\n  - Item\n" in markdown
    assert html.count(f'margin-left: {MAX_PARAGRAPH_INDENT * 1.5}em') == 2
    assert "100000000" not in markdown
    assert "150000000" not in html


def test_table_decoder_rejects_dimension_over_limit_before_matrix_allocation(monkeypatch):
    blob = encode_table([["a"], ["b"]])
    monkeypatch.setattr(table_decode, "MAX_TABLE_DIMENSION", 1)

    assert decode_table(blob) is None


def test_table_decoder_rejects_cell_count_over_limit_before_matrix_allocation(monkeypatch):
    blob = encode_table([["a", "b"], ["c", "d"]])
    monkeypatch.setattr(table_decode, "MAX_TABLE_CELLS", 3)

    assert decode_table(blob) is None


def test_table_encoder_and_markdown_renderer_enforce_same_limits(monkeypatch):
    monkeypatch.setattr(table_decode, "MAX_TABLE_CELLS", 3)

    with pytest.raises(ValueError, match="safety limit"):
        encode_table([["a", "b"], ["c", "d"]])
    assert table_to_markdown({"rows": [["a", "b"], ["c", "d"]]}) == ""


def test_paperkit_png_renderer_checks_finite_dimensions_and_pixel_budget():
    source = (ROOT / "notesctl-paperkit-decode.swift").read_text(encoding="utf-8")

    assert "private let maxPNGDimension = 8_192" in source
    assert "private let maxPNGPixelCount = 16 * 1_024 * 1_024" in source
    assert "rawWidth.isFinite, rawHeight.isFinite" in source
    assert "width <= maxPNGPixelCount / height" in source
    assert "guard let dimensions = bitmapDimensions(for: bounds)" in source


def test_native_paper_helpers_bound_ipc_and_reference_blobs():
    decode = (ROOT / "notesctl-paperkit-decode.swift").read_text(encoding="utf-8")
    create = (ROOT / "notesctl-paperkit-create.swift").read_text(encoding="utf-8")
    legacy = (ROOT / "notesctl-paper.m").read_text(encoding="utf-8")

    assert "private let maxRequestBytes = 1_048_576" in decode
    assert "private let maxRequestBytes = 8 * 1_024 * 1_024" in create
    assert "readToEnd()" not in decode
    assert "readDataToEndOfFile()" not in create
    assert "import SQLite3" not in decode
    assert "FROM Reference" not in decode
    assert "NOTESCTL_MAX_REFERENCE_BYTES" in legacy
    assert "WHERE length(Data) <= ? ORDER BY length(Data) DESC LIMIT ?" in legacy


def test_note_body_with_too_many_lines_is_refused_before_building_blocks():
    # Each line becomes a block dict; a few KB of gzip can carry millions.
    note = decode_note(gzip.compress(build_note_store_proto("a\n" * 500_000, [])))

    assert len(note.blocks) <= MAX_NOTE_LINES
    assert note.decode_failed


def test_note_body_past_sixteen_mib_is_refused():
    note = decode_note(gzip.compress(build_note_store_proto("a" * (20 * 1024 * 1024), [])))

    assert note.text == ""
    assert note.decode_failed


def test_table_cells_are_not_decompressed_into_their_own_allowance(monkeypatch):
    # Each cell holds gzip that expands to a million characters. Cells are raw
    # Note messages, so the gzip is never opened. ("{" keeps the old decoder's
    # payload sniffing from tripping the field cap first.)
    bomb = gzip.compress(encode_string_field(2, "{" * 1_000_000))
    monkeypatch.setattr(proto_builders, "_note_entry", lambda _text: encode_bytes_field(10, bomb))

    table = decode_table(encode_table([["a", "b"]]))

    assert table is None or all(len(cell) < 1_000 for cell in table["rows"][0])


def test_table_cell_text_has_a_running_total(monkeypatch):
    monkeypatch.setattr(table_decode, "MAX_TABLE_TEXT_CHARS", 5)

    assert decode_table(encode_table([["abc", "def"]])) is None
    assert decode_table(encode_table([["ab", "cd"]]))["rows"] == [["ab", "cd"]]
