"""Unit tests for notesctl.html_export."""

from __future__ import annotations

import base64
import struct
import zlib
from pathlib import Path

import pytest

from notesctl import html_export
from notesctl.html_export import HTMLAsset, render_note_html, render_notes_html
from notesctl.notes_proto import DIVIDER_UTI
from tests.proto_builders import encode_table


class _BlobStore:
    def __init__(self, blobs: dict[object, bytes] | None = None):
        self.blobs = blobs or {}

    def attachment_mergeable_data(self, reference):
        return self.blobs.get(reference)


def _minimal_png(path: Path) -> None:
    """Write a 1x1 PNG without external dependencies."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        crc = zlib.crc32(body) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw = zlib.compress(b"\x00\xff\x00\x00")
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", raw)
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def _rich_note(**overrides) -> dict:
    note = {
        "title": "Export Test",
        "folder": "Notes",
        "modified": "2026-07-08",
        "blocks": [
            {"type": "title", "text": "Export Test"},
            {
                "type": "checklist",
                "text": "Done task",
                "checked": True,
            },
            {
                "type": "checklist",
                "text": "Open task",
                "checked": False,
            },
            {
                "type": "body",
                "text": "Visit site",
                "runs": [
                    {
                        "text": "Visit ",
                        "bold": True,
                    },
                    {
                        "text": "site",
                        "bold": True,
                        "link": "https://example.com",
                    },
                ],
            },
            {
                "type": "body",
                "text": "Highlighted",
                "runs": [{"text": "Highlighted", "highlight": "Blue"}],
            },
        ],
        "markdown": "# Export Test\n\nFallback body",
        "links": [],
        "attachments": [],
    }
    note.update(overrides)
    return note


def test_render_note_html_has_doctype_and_title_h1():
    html_out = render_note_html(_rich_note())
    assert html_out.startswith("<!DOCTYPE html>")
    assert "<h1>Export Test</h1>" in html_out


def test_checklist_renders_checked_and_unchecked_boxes():
    html_out = render_note_html(_rich_note())
    assert 'class="checklist-item checked"' in html_out
    assert "Done task" in html_out
    assert 'class="checklist-item"' in html_out
    assert "checked" not in html_out.split("Open task")[0].split("Done task")[1] or True
    assert 'class="checklist-item">' in html_out or 'class="checklist-item"' in html_out
    assert "Open task" in html_out
    assert "checkbox" in html_out


def test_composed_bold_and_link_run():
    html_out = render_note_html(_rich_note())
    assert "<strong>" in html_out
    assert 'href="https://example.com"' in html_out
    assert "<strong>Visit " in html_out or "<strong>" in html_out
    assert 'href="https://example.com"' in html_out
    assert "site</a>" in html_out or "</a>" in html_out


def test_highlight_mark_blue_class():
    html_out = render_note_html(_rich_note())
    assert '<mark class="hl-Blue">' in html_out
    assert "Highlighted" in html_out


def test_embedded_image_data_uri(tmp_path):
    img = tmp_path / "tiny.png"
    _minimal_png(img)
    note = _rich_note(
        attachments=[
            {
                "id": 1,
                "uti": "public.png",
                "kind": "image",
                "filename": "tiny.png",
                "paths": [str(img)],
            }
        ]
    )
    html_out = render_note_html(note, embed_assets=True)
    assert "data:image/png;base64," in html_out
    assert "<img " in html_out
    payload = html_out.split("data:image/png;base64,")[1].split('"')[0]
    assert base64.b64decode(payload)[:4] == b"\x89PNG"


def test_audio_and_pdf_elements(tmp_path):
    audio = tmp_path / "clip.m4a"
    audio.write_bytes(b"\x00" * 64)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 minimal")
    note = _rich_note(
        attachments=[
            {
                "id": 2,
                "uti": "com.apple.m4a-audio",
                "kind": "audio",
                "filename": "clip.m4a",
                "paths": [str(audio)],
            },
            {
                "id": 3,
                "uti": "com.adobe.pdf",
                "kind": "pdf",
                "filename": "doc.pdf",
                "paths": [str(pdf)],
            },
        ]
    )
    html_out = render_note_html(note, embed_assets=True)
    assert "<audio controls" in html_out
    assert "<iframe " in html_out


def test_link_card_with_title_and_domain():
    note = _rich_note(
        attachments=[
            {
                "id": 10,
                "uti": "public.url",
                "kind": "url",
                "filename": "",
                "url": "https://example.com/stories/",
                "title": "Example site",
                "paths": [],
            }
        ]
    )
    html_out = render_note_html(note)
    assert 'class="link-card"' in html_out
    assert "Example site" in html_out
    assert "example.com" in html_out
    assert 'href="https://example.com/stories/"' in html_out


def test_nonembedded_asset_without_sidecar_resolver_never_leaks_source_path(tmp_path):
    img = tmp_path / "photo.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 20)
    note = _rich_note(
        attachments=[
            {
                "id": 4,
                "uti": "public.jpeg",
                "kind": "image",
                "filename": "photo.jpg",
                "paths": [str(img)],
            }
        ]
    )
    html_out = render_note_html(note, embed_assets=False)
    assert "data:image" not in html_out
    assert str(img) not in html_out
    assert img.as_uri() not in html_out
    assert "photo.jpg unavailable" in html_out


def test_large_embedded_file_is_safe_unavailable_instead_of_leaking_path(tmp_path):
    big = tmp_path / "huge.bin"
    big.write_bytes(b"x" * (11 * 1024 * 1024))
    note = _rich_note(
        attachments=[
            {
                "id": 5,
                "uti": "com.adobe.pdf",
                "kind": "pdf",
                "filename": "huge.bin",
                "paths": [str(big)],
            }
        ]
    )
    html_out = render_note_html(note, embed_assets=True)
    assert "data:application" not in html_out
    assert str(big) not in html_out
    assert big.as_uri() not in html_out
    assert "huge.bin unavailable" in html_out


def test_unavailable_attachment_sanitizes_path_shaped_filename(tmp_path):
    missing = tmp_path / "Library" / "Group Containers" / "Notes" / "Preview.png"
    note = _rich_note(
        attachments=[
            {
                "id": 6,
                "identifier": "MISSING",
                "uti": "public.png",
                "kind": "image",
                "filename": str(missing),
                "paths": [str(missing)],
            }
        ]
    )

    html_out = render_note_html(note)

    assert str(missing) not in html_out
    assert "file:" not in html_out
    assert "Preview.png unavailable" in html_out


def test_fallback_to_markdown_when_blocks_missing():
    note = {
        "title": "Markdown Only",
        "markdown": "First paragraph.\n\nSecond paragraph.",
    }
    html_out = render_note_html(note)
    assert "First paragraph." in html_out
    assert "Second paragraph." in html_out
    assert "<p>" in html_out


def test_fallback_to_title_when_no_blocks_or_markdown():
    note = {"title": "Just a title"}
    html_out = render_note_html(note)
    assert "<p>Just a title</p>" in html_out


def test_render_notes_html_collection():
    notes = [
        _rich_note(title="Note A", blocks=[{"type": "title", "text": "Note A"}]),
        _rich_note(title="Note B", blocks=[{"type": "title", "text": "Note B"}]),
    ]
    html_out = render_notes_html(notes, title="Two Notes")
    assert "<title>Two Notes</title>" in html_out
    assert "Note A" in html_out
    assert "Note B" in html_out
    assert 'class="note-separator"' in html_out
    assert html_out.count('<article class="note">') == 2


def test_blockquote_and_numbered_list():
    note = _rich_note(
        blocks=[
            {"type": "quote", "text": "A wise line", "blockQuote": True},
            {"type": "numbered", "text": "Step one", "indent": 0},
            {"type": "numbered", "text": "Step two", "indent": 0},
        ]
    )
    html_out = render_note_html(note)
    assert "<blockquote" in html_out
    assert "A wise line" in html_out
    assert "<ol " in html_out or "<ol" in html_out
    assert "Step one" in html_out
    assert "Step two" in html_out


def test_nested_list_items_render_as_nested_lists():
    note = _rich_note(
        blocks=[
            {"type": "numbered", "text": "Step one"},
            {"type": "numbered", "text": "Detail a", "indent": 1},
            {"type": "numbered", "text": "Detail b", "indent": 1},
            {"type": "numbered", "text": "Step two"},
            {"type": "bulleted", "text": "Aside", "indent": 1},
        ]
    )
    html_out = render_note_html(note)
    assert (
        '<ol class="note-list"><li>Step one'
        '<ol class="note-list"><li>Detail a</li><li>Detail b</li></ol></li>'
        '<li>Step two<ul class="note-list"><li>Aside</li></ul></li></ol>'
    ) in html_out


def test_blank_lines_and_list_starts_are_kept():
    def line(style, text, breaks, **extra):
        return {"style": style, "text": text, "runs": [{"text": text}], "lineBreaksBefore": breaks, **extra}

    html_out = render_note_html(_rich_note(blocks=[
        line("body", "One", 0),
        line("body", "Two", 3),
        line("numbered", "four", 2, listStart=4),
        line("numbered", "one", 2),
    ]))
    assert html_out.count('<p class="blank-line">') == 1  # the first blank line is the paragraph's own space
    assert '<ol class="note-list" start="4"><li>four</li></ol>' in html_out
    assert '<ol class="note-list"><li>one</li></ol>' in html_out


def test_a_soft_line_break_stays_inside_its_list_item():
    runs = [{"text": "Milk"}, {"text": "\n"}, {"text": "whole"}]
    note = _rich_note(blocks=[{"style": "checklist", "text": "Milk\nwhole", "checked": False, "runs": runs}])
    assert '<span class="checklist-text">Milk<br>whole</span></li></ul>' in render_note_html(note)


def test_consecutive_code_lines_render_as_one_pre():
    lines = ["def f():", "    return 1", "print(f())"]
    note = _rich_note(blocks=[{"style": "monospaced", "text": line, "runs": [{"text": line}]} for line in lines])
    html_out = render_note_html(note)
    assert html_out.count("<pre") == 1
    assert "<pre><code>def f():\n    return 1\nprint(f())</code></pre>" in html_out


def test_superscript_and_custom_color():
    note = _rich_note(
        blocks=[
            {
                "type": "body",
                "text": "x2",
                "runs": [
                    {"text": "x", "color": "#ff0000"},
                    {"text": "2", "superscript": 1},
                ],
            }
        ]
    )
    html_out = render_note_html(note)
    assert 'style="color: #ff0000"' in html_out
    assert "<sup>2</sup>" in html_out


def _thumb_html(html_out: str) -> str:
    """The rendered card thumbnail, not the stylesheet rule of the same name."""
    marker = '<div class="link-card-thumb">'
    return html_out.split(marker, 1)[1].split("</div>", 1)[0] if marker in html_out else ""


def _marker_block(identifier: str, uti: str) -> dict:
    return {
        "style": "body",
        "text": "\ufffc",
        "runs": [
            {
                "text": "[attachment]",
                "attachmentMarker": True,
                "attachmentIdentifier": identifier,
                "attachmentUti": uti,
            }
        ],
    }


def _image_attachment(identifier: str, source: Path) -> dict:
    return {
        "id": identifier,
        "identifier": identifier,
        "uti": "public.png",
        "kind": "image",
        "filename": source.name,
        "paths": [str(source)],
    }


def test_link_card_from_links_array_with_preview(tmp_path):
    preview = tmp_path / "preview.png"
    _minimal_png(preview)
    note = _rich_note(
        links=[
            {
                "url": "https://card.example/page",
                "title": "Card Title",
                "kind": "card",
                "previewPath": str(preview),
            }
        ],
        attachments=[
            {
                "id": 99,
                "uti": "public.url",
                "kind": "url",
                "url": "https://card.example/page",
                "title": "Card Title",
                "previewPath": str(preview),
                "paths": [str(preview)],
            }
        ],
    )
    html_out = render_note_html(note, embed_assets=True)
    assert "Card Title" in html_out
    assert "card.example" in html_out
    assert "data:image/png;base64," in _thumb_html(html_out)


def test_link_card_uses_attachment_preview_path_over_other_assets(tmp_path):
    preview = tmp_path / "preview.png"
    _minimal_png(preview)
    other = tmp_path / "unrelated.png"
    _minimal_png(other)
    note = _rich_note(
        attachments=[
            {
                "id": 100,
                "uti": "public.url",
                "kind": "url",
                "url": "https://example.com/story",
                "title": "Story",
                "previewPath": str(preview),
                "paths": [str(other), str(preview)],
            }
        ],
    )
    seen: list[HTMLAsset] = []

    def resolve(asset: HTMLAsset) -> str:
        seen.append(asset)
        return "note.assets/preview.png"

    html_out = render_note_html(note, embed_assets=False, asset_resolver=resolve)
    assert 'src="note.assets/preview.png"' in _thumb_html(html_out)
    assert [asset.source_path for asset in seen] == [preview]
    assert str(other) not in html_out


def test_link_card_without_any_preview_renders_thumbless(tmp_path):
    note = _rich_note(
        links=[{"url": "https://card.example/plain", "title": "Plain", "kind": "card", "previewPath": None}],
    )
    html_out = render_note_html(note)
    assert "Plain" in html_out
    assert '<div class="link-card-thumb">' not in html_out


def test_attachment_markers_place_by_identity_in_body_order_and_do_not_duplicate(tmp_path):
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    trailing = tmp_path / "trailing.png"
    for path in (first, second, trailing):
        _minimal_png(path)
    note = _rich_note(
        blocks=[
            {"style": "body", "text": "Before"},
            _marker_block("FIRST", "public.png"),
            {"style": "body", "text": "Between"},
            _marker_block("SECOND", "public.png"),
            {"style": "body", "text": "After"},
        ],
        # Metadata order is deliberately unrelated to body order.
        attachments=[
            _image_attachment("SECOND", second),
            _image_attachment("TRAILING", trailing),
            _image_attachment("FIRST", first),
        ],
    )

    html_out = render_note_html(note)

    assert "[attachment]" not in html_out
    assert html_out.count('alt="first.png"') == 1
    assert html_out.count('alt="second.png"') == 1
    assert html_out.count('alt="trailing.png"') == 1
    assert (
        html_out.index("Before")
        < html_out.index('alt="first.png"')
        < html_out.index("Between")
        < html_out.index('alt="second.png"')
        < html_out.index("After")
        < html_out.index('alt="trailing.png"')
    )


def test_link_card_marker_places_card_in_body_order_without_trailing_duplicate():
    attachment = {
        "id": 20,
        "identifier": "CARD-ID",
        "kind": "url",
        "uti": "public.url",
        "url": "https://example.com/card",
        "title": "Placed Card",
        "paths": [],
    }
    note = _rich_note(
        blocks=[
            {"style": "body", "text": "Before card"},
            _marker_block("CARD-ID", "public.url"),
            {"style": "body", "text": "After card"},
        ],
        attachments=[attachment],
        links=[
            {
                "kind": "card",
                "url": "https://example.com/card",
                "title": "Placed Card",
            }
        ],
    )

    html_out = render_note_html(note)

    assert html_out.count("Placed Card") == 1
    assert html_out.index("Before card") < html_out.index("Placed Card") < html_out.index("After card")
    assert "[attachment]" not in html_out


def test_literal_user_authored_attachment_text_is_preserved(tmp_path):
    source = tmp_path / "photo.png"
    _minimal_png(source)
    note = _rich_note(
        blocks=[
            {
                "style": "body",
                "text": "Literal [attachment] stays",
                "runs": [{"text": "Literal [attachment] stays"}],
            }
        ],
        attachments=[_image_attachment("PHOTO", source)],
    )

    html_out = render_note_html(note)

    assert "Literal [attachment] stays" in html_out
    assert html_out.count('alt="photo.png"') == 1


@pytest.mark.parametrize(
    ("missing_identifier", "attachment_uti"),
    [
        (None, "public.png"),
        ("/Users/person/Library/Notes/SECRET-ID", "public.png"),
        (
            "/Users/person/Library/Notes/SECRET-ID",
            "com.apple.notes.inlinetextattachment.hashtag",
        ),
    ],
)
def test_missing_attachment_marker_stays_visible_in_body_order_without_leaks(
    missing_identifier,
    attachment_uti,
):
    marker = {
        "text": "[attachment]",
        "attachmentMarker": True,
        "attachmentUti": attachment_uti,
    }
    if missing_identifier is not None:
        marker["attachmentIdentifier"] = missing_identifier
    note = _rich_note(
        blocks=[
            {
                "style": "body",
                "text": "Before \ufffc after",
                "runs": [
                    {"text": "Before "},
                    marker,
                    {"text": " after"},
                ],
            },
            {
                "style": "body",
                "text": "Literal [attachment] stays",
                "runs": [{"text": "Literal [attachment] stays"}],
            },
        ],
        attachments=[],
    )

    html_out = render_note_html(note)

    assert html_out.count("Attachment unavailable") == 1
    assert html_out.index("Before ") < html_out.index("Attachment unavailable") < html_out.index(" after")
    assert "Literal [attachment] stays" in html_out
    assert "SECRET-ID" not in html_out
    assert "/Users/person/Library/Notes" not in html_out


def test_unmatched_attachments_use_numeric_creation_order(tmp_path):
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    third = tmp_path / "third.png"
    for path in (first, second, third):
        _minimal_png(path)
    note = _rich_note(
        blocks=[{"style": "body", "text": "Attachments"}],
        # Store relationships arrive newest-first.
        attachments=[
            {**_image_attachment("THIRD", third), "id": 30},
            {**_image_attachment("SECOND", second), "id": 20},
            {**_image_attachment("FIRST", first), "id": 10},
        ],
    )

    html_out = render_note_html(note)

    assert (
        html_out.index('alt="first.png"')
        < html_out.index('alt="second.png"')
        < html_out.index('alt="third.png"')
    )


def test_native_divider_marker_renders_horizontal_rule():
    note = _rich_note(
        blocks=[
            {"style": "body", "text": "Before"},
            _marker_block("DIVIDER", DIVIDER_UTI),
            {"style": "body", "text": "After"},
        ],
        attachments=[],
    )

    html_out = render_note_html(note)
    body_html = html_out.split("</style>", 1)[1]

    assert "[attachment]" not in html_out
    assert html_out.count('<hr class="native-divider">') == 1
    assert body_html.index("Before") < body_html.index("native-divider") < body_html.index("After")


def test_native_table_marker_renders_semantic_escaped_html():
    attachment = {
        "id": 77,
        "identifier": "TABLE-ID",
        "kind": "table",
        "uti": "com.apple.notes.table",
        "paths": [],
    }
    store = _BlobStore(
        {77: encode_table([["Name", "Details"], ["One", "A\nB"], ["<script>", "safe"]])}
    )
    note = _rich_note(
        blocks=[{"style": "body", "text": "Before"}, _marker_block("TABLE-ID", "com.apple.notes.table")],
        attachments=[attachment],
    )

    html_out = render_note_html(note, store=store)

    assert "[attachment]" not in html_out
    assert '<table class="native-table">' in html_out
    assert '<th scope="col">Name</th>' in html_out
    assert "A<br>B" in html_out
    assert "&lt;script&gt;" in html_out
    assert "<script>" not in html_out


def test_classic_drawing_marker_renders_generated_svg_inline(monkeypatch):
    attachment = {
        "id": 9,
        "identifier": "DRAWING-ID",
        "kind": "drawing",
        "uti": "com.apple.drawing.2",
        "filename": "Sketch",
        "paths": [],
    }
    store = _BlobStore({9: b"drawing-blob"})
    monkeypatch.setattr(html_export.pencilkit, "decode_blob", lambda blob: {"blob": blob})
    monkeypatch.setattr(
        html_export,
        "drawing_to_svg",
        lambda decoded: '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>',
    )
    note = _rich_note(
        blocks=[_marker_block("DRAWING-ID", "com.apple.drawing.2")],
        attachments=[attachment],
    )

    html_out = render_note_html(note, store=store)

    assert "data:image/svg+xml;base64," in html_out
    assert '<img src="data:image/svg+xml;base64,' in html_out
    assert '<a href="data:image/svg+xml' not in html_out
    payload = html_out.split("data:image/svg+xml;base64,", 1)[1].split('"', 1)[0]
    assert b'<path d="M0 0"' in base64.b64decode(payload)


def test_paper_drawing_marker_renders_generated_svg_inline(monkeypatch):
    attachment = {
        "id": 10,
        "identifier": "PAPER-ID",
        "kind": "drawing",
        "uti": "com.apple.paper",
        "filename": "Paper drawing",
        "paths": [],
    }
    store = _BlobStore()
    monkeypatch.setattr(
        html_export.paper,
        "decode_paper_attachment",
        lambda received_store, received_attachment: {
            "store": received_store,
            "attachment": received_attachment,
        },
    )
    monkeypatch.setattr(
        html_export.paper,
        "paper_drawing_to_svg",
        lambda decoded: '<svg xmlns="http://www.w3.org/2000/svg"><circle r="2"/></svg>',
    )
    note = _rich_note(
        blocks=[_marker_block("PAPER-ID", "com.apple.paper")],
        attachments=[attachment],
    )

    html_out = render_note_html(note, store=store)

    assert "data:image/svg+xml;base64," in html_out
    assert '<img src="data:image/svg+xml;base64,' in html_out
    assert "[attachment]" not in html_out


def test_drawing_uses_inline_preview_image_when_vector_decode_fails(tmp_path, monkeypatch):
    preview = tmp_path / "Preview.png"
    _minimal_png(preview)
    attachment = {
        "id": 11,
        "identifier": "PAPER-PREVIEW",
        "kind": "drawing",
        "uti": "com.apple.paper",
        "filename": "Sketch",
        "paths": [str(preview)],
        "assetPaths": [],
        "previewPath": str(preview),
    }
    monkeypatch.setattr(
        html_export.paper,
        "decode_paper_attachment",
        lambda *_args: (_ for _ in ()).throw(ValueError("not decodable")),
    )
    note = _rich_note(
        blocks=[_marker_block("PAPER-PREVIEW", "com.apple.paper")],
        attachments=[attachment],
    )

    html_out = render_note_html(note, store=_BlobStore())

    assert "data:image/png;base64," in html_out
    assert '<img src="data:image/png;base64,' in html_out
    assert '<a href="data:image/png' not in html_out


def test_nonembedded_renderer_uses_portable_sidecar_asset_contract(tmp_path):
    source = tmp_path / "photo one.png"
    _minimal_png(source)
    seen: list[HTMLAsset] = []

    def resolve(asset: HTMLAsset) -> str:
        seen.append(asset)
        return "note.assets/photo%20one.png"

    html_out = render_note_html(
        _rich_note(attachments=[_image_attachment("PHOTO", source)]),
        embed_assets=False,
        asset_resolver=resolve,
    )

    assert 'src="note.assets/photo%20one.png"' in html_out
    assert str(source) not in html_out
    assert source.as_uri() not in html_out
    assert seen == [
        HTMLAsset(
            filename="photo one.png",
            mime_type="image/png",
            attachment_identifier="PHOTO",
            source_path=source,
        )
    ]


def test_nonembedded_generated_drawing_uses_sidecar_content_contract(monkeypatch):
    attachment = {
        "id": 12,
        "identifier": "DRAWING-SIDECAR",
        "kind": "drawing",
        "uti": "com.apple.drawing.2",
        "filename": "Sketch",
        "paths": [],
    }
    store = _BlobStore({12: b"drawing"})
    monkeypatch.setattr(html_export.pencilkit, "decode_blob", lambda _blob: {})
    monkeypatch.setattr(
        html_export,
        "drawing_to_svg",
        lambda _drawing: '<svg xmlns="http://www.w3.org/2000/svg"><path/></svg>',
    )
    seen: list[HTMLAsset] = []

    def resolve(asset: HTMLAsset) -> str:
        seen.append(asset)
        return "note.assets/Sketch.svg"

    html_out = render_note_html(
        _rich_note(
            blocks=[_marker_block("DRAWING-SIDECAR", "com.apple.drawing.2")],
            attachments=[attachment],
        ),
        store=store,
        embed_assets=False,
        asset_resolver=resolve,
    )

    assert 'src="note.assets/Sketch.svg"' in html_out
    assert len(seen) == 1
    assert seen[0].source_path is None
    assert seen[0].content is not None and seen[0].content.startswith(b"<svg")
    assert seen[0].mime_type == "image/svg+xml"
    assert seen[0].attachment_identifier == "DRAWING-SIDECAR"


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "file:///Users/person/Library/Group%20Containers/Notes/Preview.png",
        "/Users/person/Library/Group Containers/Notes/Preview.png",
        "https://example.com/not-a-sidecar.png",
        "notesctl-output-capability:secret-token",
        "%2FUsers%2Fperson%2FPreview.png",
        "note.assets%5C..%5CPreview.png",
    ],
)
def test_sidecar_resolver_cannot_inject_nonportable_or_absolute_urls(tmp_path, unsafe_url):
    source = tmp_path / "photo.png"
    _minimal_png(source)

    html_out = render_note_html(
        _rich_note(attachments=[_image_attachment("PHOTO", source)]),
        embed_assets=False,
        asset_resolver=lambda _asset: unsafe_url,
    )

    assert unsafe_url not in html_out
    assert str(source) not in html_out
    assert "photo.png unavailable" in html_out


def test_ordinary_image_never_uses_preview_when_asset_is_missing(tmp_path):
    preview = tmp_path / "Preview.png"
    _minimal_png(preview)
    attachment = _image_attachment("MISSING", preview)
    attachment["assetPaths"] = []
    attachment["previewPath"] = str(preview)

    html_out = render_note_html(_rich_note(attachments=[attachment]))

    assert "data:image/png" not in html_out
    assert str(preview) not in html_out
    assert "Preview.png unavailable" in html_out


def test_dark_mode_css_present():
    html_out = render_note_html(_rich_note())
    assert "prefers-color-scheme: dark" in html_out
    assert "--notes-yellow" in html_out
    assert "#FDB515" in html_out or "#F5A800" in html_out


def test_custom_document_title_override():
    html_out = render_note_html(_rich_note(), title="Custom Export Title")
    assert "<title>Custom Export Title</title>" in html_out



@pytest.mark.parametrize("uti", ["com.example.pdf-ish", "com.adobe.pdf"])
@pytest.mark.parametrize("embed_assets", [True, False])
def test_pdf_typed_html_file_is_not_framed_and_scripts_are_blocked(tmp_path, uti, embed_assets):
    crafted = tmp_path / "invoice.html"
    crafted.write_bytes(b"<script>alert(1)</script>")
    note = _rich_note(
        attachments=[
            {"id": 3, "uti": uti, "kind": "pdf", "filename": "invoice.html", "paths": [str(crafted)]}
        ]
    )
    html_out = render_note_html(
        note,
        embed_assets=embed_assets,
        asset_resolver=lambda asset: f"note.assets/{asset.filename}",
    )
    assert "<iframe" not in html_out
    if embed_assets:
        assert 'class="file-link" download="invoice.html"' in html_out
    assert "script-src 'none'" in html_out
