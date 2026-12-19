"""Pure-Python tests for retained note codecs and read helpers.

These cover logic that does not require a live Notes store or the compiled
Objective-C / PencilKit helpers: the table MergableDataProto encoder round-trip,
the applenotes:// note/section link token parser, drawing SVG export, and the
protobuf attribute-run round-trips used by explicit copy-store fixtures.
"""

from __future__ import annotations

import gzip
import uuid
from dataclasses import dataclass

import pytest

from notesctl.drawing_svg import drawing_to_svg
from notesctl.notes_proto import decode_note, utf16_length
from tests.proto_builders import (
    build_attribute_run,
    build_note_store_proto,
    decode_note_runs,
)
from notesctl.store import _parse_note_link_token
from notesctl.table_decode import decode_table
from tests.proto_builders import encode_table

HIGHLIGHT_CODES = {"Purple": 1, "Pink": 2, "Orange": 3, "Mint": 4, "Blue": 5}
STYLE_CODES = {
    "title": 0,
    "heading": 1,
    "body": None,
    "bulleted": 100,
    "checklist": 103,
}


@dataclass
class _RunSpec:
    text: str
    style: str = "body"
    checked: bool | None = None
    bold: bool = False


def _encode_runs(text: str, runs: list[_RunSpec]) -> bytes:
    attributes = [
        build_attribute_run(
            utf16_length(run.text),
            style_type=STYLE_CODES.get(run.style),
            checklist_done=run.checked if run.style == "checklist" else None,
            bold=run.bold,
        )
        for run in runs
        if run.text
    ]
    return gzip.compress(build_note_store_proto(text, attributes))


# ── Table encoder round-trip ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rows",
    [
        [["A", "B"], ["1", "2"]],
        [["Name", "Score"], ["Alice", "95"], ["Bob", "88"]],
        [["single"]],
        [["r1c1", "r1c2", "r1c3"], ["r2c1", "", "r2c3"]],
    ],
)
def test_table_encode_decode_round_trip(rows):
    blob = encode_table(rows)
    decoded = decode_table(blob)
    assert decoded is not None
    assert decoded["rowCount"] == len(rows)
    assert decoded["columnCount"] == max(len(r) for r in rows)
    # cells preserved (padded rows compare against padded expectation)
    ncol = decoded["columnCount"]
    expected = [list(r) + [""] * (ncol - len(r)) for r in rows]
    assert decoded["rows"] == expected


def test_table_encode_unicode_cells():
    rows = [["café", "naïve"], ["日本語", "emoji😀"]]
    decoded = decode_table(encode_table(rows))
    assert decoded["rows"] == rows


# ── applenotes:// link token parsing ─────────────────────────────────────────


def test_parse_note_link_plain():
    info = _parse_note_link_token(
        "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111"
    )
    assert info["targetNote"] == "11111111-1111-4111-8111-111111111111"
    assert info["paragraphId"] is None


def test_parse_note_link_section():
    info = _parse_note_link_token(
        "applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111"
        "&paragraphID=22222222-2222-4222-8222-222222222222"
    )
    assert info["targetNote"] == "11111111-1111-4111-8111-111111111111"
    assert info["paragraphId"] == "22222222-2222-4222-8222-222222222222"


def test_parse_note_link_written_by_the_notes_link_editor():
    # Lower-case UUID in the path; the result is the identifier as stored.
    info = _parse_note_link_token(
        "applenotes:note/8f0c1a2b-1111-4222-8333-444455556666?ownerIdentifier=_abc"
    )
    assert info["targetNote"] == "8F0C1A2B-1111-4222-8333-444455556666"
    assert info["paragraphId"] is None


def test_parse_note_link_garbage():
    info = _parse_note_link_token("not a url")
    assert info["targetNote"] is None and info["paragraphId"] is None


def test_drawing_to_svg_round_trips_points():
    strokes = [
        {"ink": "pen", "color": {"red": 12, "green": 34, "blue": 56, "alpha": 1.0},
         "width": 2, "points": [{"x": 0, "y": 0}, {"x": 10, "y": 10}]}
    ]
    svg = drawing_to_svg({"strokes": strokes})
    assert "<path" in svg
    assert "rgba(12,34,56,1.0)" in svg
    assert "M 0 0 L 10 10" in svg


# ── Protobuf section-UUID + highlight round-trips ────────────────────────────


def test_paragraph_section_uuid_round_trip():
    section = uuid.uuid4().bytes
    run = build_attribute_run(5, style_type=1, section_uuid=section)
    text = "Hello"
    blob = build_note_store_proto(text, [run])
    decoded_text, runs = decode_note_runs(blob)
    assert decoded_text == text
    assert runs[0].paragraph_uuid == section


def test_highlight_round_trip_all_colors():
    for name, code in HIGHLIGHT_CODES.items():
        run = build_attribute_run(4, highlight=code)
        blob = build_note_store_proto("word", [run])
        note = decode_note(blob)
        runs = [r for b in note.blocks for r in b.get("runs", [])]
        assert any(r.get("highlight") == name for r in runs), name


def test_checklist_done_bit_round_trip():
    run_done = build_attribute_run(3, style_type=103, checklist_done=True)
    run_todo = build_attribute_run(3, style_type=103, checklist_done=False)
    note_done = decode_note(build_note_store_proto("abc", [run_done]))
    note_todo = decode_note(build_note_store_proto("abc", [run_todo]))
    assert note_done.blocks[0]["checked"] is True
    assert note_todo.blocks[0]["checked"] is False


# UTF-16 attribute-run lengths in explicit fixture encoding


def test_encode_runs_stores_utf16_lengths_for_emoji():
    title = "Emoji 🤸 offset test"  # 19 characters, 20 UTF-16 units
    text = f"{title}\nSummary\nSample test line"
    blob = _encode_runs(
        text,
        [
            _RunSpec(title + "\n", style="title"),
            _RunSpec("Summary\n", style="heading"),
            _RunSpec("Sample test line", style="bulleted"),
        ],
    )
    decoded_text, runs = decode_note_runs(blob)
    assert decoded_text == text
    # Raw stored lengths must be UTF-16 code units (Apple's convention), not
    # Python character counts: the emoji title line is 21 units, not 20.
    assert [run.length for run in runs] == [21, 8, 16]


def test_encode_runs_round_trips_emoji_blocks_through_decode():
    text = "Ti🤸tle\nbo🎉dy\ndone 🤸"
    blob = _encode_runs(
        text,
        [
            _RunSpec("Ti🤸tle\n", style="title"),
            _RunSpec("bo🎉dy\n", style="body", bold=True),
            _RunSpec("done 🤸", style="checklist", checked=True),
        ],
    )
    note = decode_note(blob)
    assert [(b["style"], b["text"]) for b in note.blocks] == [
        ("title", "Ti🤸tle"),
        ("body", "bo🎉dy"),
        ("checklist", "done 🤸"),
    ]
    assert note.blocks[2]["checked"] is True
    bold = [r for b in note.blocks for r in b.get("runs", []) if r.get("bold")]
    assert [r["text"] for r in bold] == ["bo🎉dy"]
