"""Apple Notes ZDATA protobuf decoder.

Wire format follows the community reverse-engineered schema from
threeplanetssoftware/apple_cloud_notes_parser and RhetTbull/apple-notes-parser.
"""

from __future__ import annotations

import math
import re
import struct
import zlib
from dataclasses import dataclass, field, replace
from itertools import groupby

# Hard ceiling on decompressed note payload size to defend against zip bombs.
# Apple Notes bodies are text; even very large notes are well under this.
MAX_DECODED_BYTES = 16 * 1024 * 1024

# Each body line becomes a block dict plus run dicts. A few KB of gzip can hold
# millions of short lines, so a body with more lines than this is refused
# before any block is built.
MAX_NOTE_LINES = 100_000

# A compact malicious protobuf can otherwise expand into millions of Python
# objects even while staying below the byte cap.
MAX_PROTO_FIELD_VALUES = 100_000

# Paragraph indentation is a small presentation value. Capping it prevents a
# crafted protobuf from turning a few bytes into an enormous Markdown prefix.
MAX_PARAGRAPH_INDENT = 64

ATTACHMENT_CHAR = "\ufffc"
UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)
INLINE_TOKEN_UTI_PREFIX = "com.apple.notes.inlinetextattachment."
DIVIDER_UTI = "com.apple.notes.inlinetextattachment.dividerline"
# A scan or photo gallery: a container with no file of its own, only child images.
GALLERY_UTI = "com.apple.notes.gallery"

STYLE_NAMES = {
    0: "title",
    1: "heading",
    2: "subheading",
    4: "monospaced",
    100: "bulleted",
    101: "dashed",
    102: "numbered",
    103: "checklist",
}

HIGHLIGHT_NAMES = {
    1: "Purple",
    2: "Pink",
    3: "Orange",
    4: "Mint",
    5: "Blue",
}

ALIGNMENT_NAMES = {
    0: "left",
    1: "center",
    2: "right",
    3: "justify",
}

LIST_STYLES = frozenset({"bulleted", "dashed", "numbered", "checklist"})


def bounded_paragraph_indent(value: object) -> int:
    """Return a safe paragraph indentation level for decoded/rendered data."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return min(MAX_PARAGRAPH_INDENT, max(0, value))


@dataclass
class ParsedAttributeRun:
    length: int = 0
    style_type: int | None = None
    # False when the run has no paragraph-style message at all, as on an
    # inline token glyph (hashtag, mention, link chip): it says nothing about
    # its paragraph's style.
    has_paragraph_style: bool = False
    checklist_done: bool | None = None
    alignment: str = "left"
    indent: int = 0
    block_quote: bool = False
    bold: bool = False
    italic: bool = False
    underlined: bool = False
    strikethrough: bool = False
    link: str | None = None
    attachment_id: str | None = None
    attachment_uti: str | None = None
    paragraph_uuid: bytes | None = None
    highlight: str | None = None
    color: str | dict | None = None
    superscript: int | None = None
    font_name: str | None = None
    font_size: float | None = None


@dataclass
class DecodedNote:
    text: str
    plain_text: str
    blocks: list[dict]
    links: list[dict]
    attachment_identifiers: list[str]
    utis: list[str]
    markdown: str
    token_runs: list[dict] = field(default_factory=list)
    # True when a non-empty body could not be decoded (corrupt, too large, or
    # encrypted). The note then reads as empty, but its length is unknown.
    decode_failed: bool = False


def _empty_note(*, decode_failed: bool = False) -> DecodedNote:
    return DecodedNote(
        text="",
        plain_text="",
        blocks=[],
        links=[],
        attachment_identifiers=[],
        utis=[],
        markdown="",
        token_runs=[],
        decode_failed=decode_failed,
    )


def read_varint(data: bytes, offset: int = 0) -> tuple[int, int] | None:
    shift = 0
    value = 0
    for i in range(offset, min(offset + 10, len(data))):
        byte = data[i]
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, i + 1
        shift += 7
    return None


def parse_fields(data: bytes) -> dict[int, list[object]]:
    fields: dict[int, list[object]] = {}
    offset = 0
    value_count = 0

    def append_value(field_number: int, value: object) -> None:
        nonlocal value_count
        value_count += 1
        if value_count > MAX_PROTO_FIELD_VALUES:
            raise ValueError("protobuf contains too many field values")
        fields.setdefault(field_number, []).append(value)

    while offset < len(data):
        tag_result = read_varint(data, offset)
        if not tag_result:
            break
        tag_value, offset = tag_result
        wire_type = tag_value & 0x7
        field_number = tag_value >> 3
        if field_number == 0:
            break
        if wire_type == 0:
            value_result = read_varint(data, offset)
            if not value_result:
                break
            value, offset = value_result
            append_value(field_number, value)
        elif wire_type == 1:
            if offset + 8 > len(data):
                break
            append_value(field_number, data[offset : offset + 8])
            offset += 8
        elif wire_type == 2:
            length_result = read_varint(data, offset)
            if not length_result:
                break
            length, offset = length_result
            if length < 0 or offset + length > len(data):
                break
            append_value(field_number, data[offset : offset + length])
            offset += length
        elif wire_type == 5:
            if offset + 4 > len(data):
                break
            append_value(field_number, data[offset : offset + 4])
            offset += 4
        else:
            break
    return fields


def _first_bytes(fields: dict[int, list[object]], field_number: int) -> bytes | None:
    values = fields.get(field_number)
    if not values:
        return None
    value = values[0]
    return value if isinstance(value, bytes) else None


def _first_varint(fields: dict[int, list[object]], field_number: int) -> int | None:
    values = fields.get(field_number)
    if not values:
        return None
    value = values[0]
    return value if isinstance(value, int) else None


def _first_fixed32(fields: dict[int, list[object]], field_number: int) -> float | None:
    """Return the first 32-bit float, or ``None`` when it is missing or not finite."""
    values = fields.get(field_number)
    if not values:
        return None
    value = values[0]
    if not isinstance(value, bytes) or len(value) != 4:
        return None
    try:
        number = struct.unpack("<f", value)[0]
    except struct.error:
        return None
    # NaN or infinity in a colour or font size is malformed data, not a value.
    return number if math.isfinite(number) else None


def _decode_utf8(blob: bytes) -> str | None:
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError:
        return None


# Notes stores Shift-Return, a line break inside one paragraph, as U+2028.
SOFT_LINE_BREAK = "\u2028"


def _normalize_paragraph_endings(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2029", "\n")


def _normalize_line_endings(text: str) -> str:
    return _normalize_paragraph_endings(text).replace(SOFT_LINE_BREAK, "\n")


def _normalize_run_line_endings(
    text: str, runs: list[ParsedAttributeRun]
) -> tuple[str, list[ParsedAttributeRun]]:
    """Normalize paragraph endings run by run, keeping every run length in step.

    Soft line breaks stay as they are, so that ``_build_blocks`` can tell them
    from paragraph endings.

    A CRLF becomes a single line feed, so normalizing the whole text would
    shift every later run by one character. Each run's slice is normalized
    instead and its length recounted; a CRLF split across two runs still
    yields one line break.
    """
    if not any(mark in text for mark in ("\r", "\u2029")):
        return text, runs
    parts: list[str] = []
    adjusted: list[ParsedAttributeRun] = []
    offset = 0
    after_cr = False
    for run in runs:
        if run.length <= 0:
            adjusted.append(run)
            continue
        end = advance_utf16(text, offset, run.length)
        segment = text[offset:end]
        offset = end
        if after_cr and segment.startswith("\n"):
            segment = segment[1:]
        after_cr = segment.endswith("\r")
        segment = _normalize_paragraph_endings(segment)
        parts.append(segment)
        adjusted.append(replace(run, length=utf16_length(segment)))
    tail = text[offset:]
    if after_cr and tail.startswith("\n"):
        tail = tail[1:]
    parts.append(_normalize_paragraph_endings(tail))
    return "".join(parts), adjusted


def utf16_length(text: str) -> int:
    """Length of ``text`` in UTF-16 code units.

    Apple Notes attribute-run lengths come from NSAttributedString, whose
    NSRange counts UTF-16 code units - a non-BMP character (emoji) counts as
    2, while Python ``len()`` counts it as 1. Every length written to or read
    from the store must use this unit or styles shift by one per preceding
    emoji.
    """
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def advance_utf16(text: str, index: int, units: int) -> int:
    """Return the ``str`` index ``units`` UTF-16 code units past ``index``.

    Clamps to ``len(text)``; a length that ends inside a surrogate pair
    (invalid data) consumes the whole character rather than splitting it.
    """
    # A run can cover at most ``units`` characters. When none of them needs two
    # code units (no emoji), the answer is plain arithmetic; this is nearly
    # every run, and it keeps decoding from visiting each character in Python.
    span = text[index : index + units] if units > 0 else ""
    if utf16_length(span) == len(span):
        return index + len(span)
    remaining = units
    size = len(text)
    while remaining > 0 and index < size:
        remaining -= 2 if ord(text[index]) > 0xFFFF else 1
        index += 1
    return index


def _color_from_blob(blob: bytes) -> str | dict | None:
    fields = parse_fields(blob)
    red = _first_fixed32(fields, 1)
    green = _first_fixed32(fields, 2)
    blue = _first_fixed32(fields, 3)
    alpha = _first_fixed32(fields, 4)
    if red is None and green is None and blue is None:
        return None
    red8 = max(0, min(255, round((red or 0.0) * 255)))
    green8 = max(0, min(255, round((green or 0.0) * 255)))
    blue8 = max(0, min(255, round((blue or 0.0) * 255)))
    alpha_val = 1.0 if alpha is None else max(0.0, min(1.0, alpha))
    if alpha_val >= 0.999:
        return f"#{red8:02X}{green8:02X}{blue8:02X}"
    return {
        "red": red8,
        "green": green8,
        "blue": blue8,
        "alpha": round(alpha_val, 3),
    }


def _parse_paragraph_style(blob: bytes) -> tuple[int | None, bool | None, str, int, bool, bytes | None]:
    fields = parse_fields(blob)
    style_type = _first_varint(fields, 1)
    alignment_value = _first_varint(fields, 2)
    alignment = ALIGNMENT_NAMES.get(alignment_value, "left") if alignment_value is not None else "left"
    indent = bounded_paragraph_indent(_first_varint(fields, 4))
    block_quote = bool(_first_varint(fields, 8))
    checklist_done: bool | None = None
    checklist_blob = _first_bytes(fields, 5)
    if checklist_blob is not None:
        checklist_fields = parse_fields(checklist_blob)
        done = _first_varint(checklist_fields, 2)
        if done is not None:
            checklist_done = bool(done)
    # Field 9 (macOS 27/iOS 26): the paragraph's section-link UUID (16 bytes,
    # big-endian). Target of "Copy Link to Section/Highlight".
    paragraph_uuid = _first_bytes(fields, 9)
    if paragraph_uuid is not None and len(paragraph_uuid) != 16:
        paragraph_uuid = None
    return style_type, checklist_done, alignment, indent, block_quote, paragraph_uuid


def _parse_font(blob: bytes) -> tuple[bool, bool, str | None, float | None]:
    fields = parse_fields(blob)
    hints = _first_varint(fields, 3)
    bold = hints in (1, 3) if hints is not None else False
    italic = hints in (2, 3) if hints is not None else False
    name_blob = _first_bytes(fields, 1)
    font_name = _decode_utf8(name_blob) if name_blob is not None else None
    font_size = _first_fixed32(fields, 2)
    return bold, italic, font_name, font_size


def _parse_attachment_info(blob: bytes) -> tuple[str | None, str | None]:
    fields = parse_fields(blob)
    attachment_id = None
    uti = None
    id_blob = _first_bytes(fields, 1)
    if id_blob is not None:
        attachment_id = _decode_utf8(id_blob)
    uti_blob = _first_bytes(fields, 2)
    if uti_blob is not None:
        uti = _decode_utf8(uti_blob)
    return attachment_id, uti


def parse_attribute_run(blob: bytes) -> ParsedAttributeRun:
    fields = parse_fields(blob)
    run = ParsedAttributeRun(length=_first_varint(fields, 1) or 0)

    style_blob = _first_bytes(fields, 2)
    if style_blob is not None:
        style_type, checklist_done, alignment, indent, block_quote, paragraph_uuid = _parse_paragraph_style(style_blob)
        run.has_paragraph_style = True
        run.style_type = style_type
        run.checklist_done = checklist_done
        run.alignment = alignment
        run.indent = indent
        run.block_quote = block_quote
        run.paragraph_uuid = paragraph_uuid

    font_blob = _first_bytes(fields, 3)
    if font_blob is not None:
        bold, italic, font_name, font_size = _parse_font(font_blob)
        run.bold = run.bold or bold
        run.italic = run.italic or italic
        if font_name:
            run.font_name = font_name
        if font_size is not None:
            run.font_size = font_size

    weight = _first_varint(fields, 5)
    if weight is not None:
        run.bold = run.bold or weight in (1, 3)
        run.italic = run.italic or weight in (2, 3)

    underlined = _first_varint(fields, 6)
    if underlined:
        run.underlined = True

    strikethrough = _first_varint(fields, 7)
    if strikethrough:
        run.strikethrough = True

    superscript_value = _first_varint(fields, 8)
    if superscript_value is not None:
        run.superscript = (
            superscript_value if superscript_value < (1 << 63) else superscript_value - (1 << 64)
        )

    link_blob = _first_bytes(fields, 9)
    if link_blob is not None:
        run.link = _decode_utf8(link_blob)

    color_blob = _first_bytes(fields, 10)
    if color_blob is not None:
        run.color = _color_from_blob(color_blob)

    attachment_blob = _first_bytes(fields, 12)
    if attachment_blob is not None:
        run.attachment_id, run.attachment_uti = _parse_attachment_info(attachment_blob)

    highlight_value = _first_varint(fields, 14)
    if highlight_value is not None:
        run.highlight = HIGHLIGHT_NAMES.get(highlight_value)

    return run


def _note_blob_from_payload(data: bytes) -> bytes | None:
    fields = parse_fields(data)

    document_blob = _first_bytes(fields, 2)
    if document_blob is not None:
        doc_fields = parse_fields(document_blob)
        note_blob = _first_bytes(doc_fields, 3)
        if note_blob is not None and _first_bytes(parse_fields(note_blob), 2) is not None:
            return note_blob
        text_blob = _first_bytes(doc_fields, 2)
        if text_blob is not None and _decode_utf8(text_blob) is not None and 3 not in doc_fields:
            return document_blob

    note_blob = _first_bytes(fields, 3)
    if note_blob is not None and _first_bytes(parse_fields(note_blob), 2) is not None:
        return note_blob

    text_blob = _first_bytes(fields, 2)
    if text_blob is not None and _decode_utf8(text_blob) is not None:
        return data

    return None


def _extract_note_text_and_runs(note_blob: bytes) -> tuple[str, list[ParsedAttributeRun]]:
    fields = parse_fields(note_blob)
    text_blob = _first_bytes(fields, 2)
    if text_blob is None:
        return "", []
    text = _decode_utf8(text_blob)
    if text is None:
        return "", []

    runs: list[ParsedAttributeRun] = []
    for run_blob in fields.get(5, []):
        if isinstance(run_blob, bytes):
            runs.append(parse_attribute_run(run_blob))
    return _normalize_run_line_endings(text, runs)


def _style_name(style_type: int | None) -> str:
    if style_type is None:
        return "body"
    return STYLE_NAMES.get(style_type, "body")


def _plain_text_from_raw(text: str) -> str:
    if not text:
        return ""
    plain = text.replace(ATTACHMENT_CHAR, "[attachment]")
    if UUID_RE.match(text.strip()):
        return ""
    return plain.strip()


def _collect_attachment_metadata(runs: list[ParsedAttributeRun]) -> tuple[list[str], list[str]]:
    attachment_ids: list[str] = []
    utis: list[str] = []
    for run in runs:
        if run.attachment_id and run.attachment_id not in attachment_ids:
            attachment_ids.append(run.attachment_id)
        if run.attachment_uti and run.attachment_uti not in utis:
            utis.append(run.attachment_uti)
    return attachment_ids, utis


def _collect_token_runs(text: str, runs: list[ParsedAttributeRun]) -> list[dict]:
    token_runs: list[dict] = []
    # Run lengths count UTF-16 code units; reported offsets index the Python
    # str, so advance through the text rather than summing raw lengths.
    offset = 0
    for run in runs:
        if run.length <= 0:
            continue
        if (
            run.attachment_uti
            and run.attachment_uti.startswith(INLINE_TOKEN_UTI_PREFIX)
            and run.attachment_id
        ):
            token_runs.append(
                {
                    "offset": offset,
                    "uti": run.attachment_uti,
                    "identifier": run.attachment_id,
                }
            )
        offset = advance_utf16(text, offset, run.length)
    return token_runs


def _link_metadata(run: ParsedAttributeRun) -> dict:
    meta: dict = {}
    if run.highlight:
        meta["highlight"] = run.highlight
    if run.color:
        meta["color"] = run.color
    if run.superscript is not None:
        meta["superscript"] = run.superscript
    if run.bold:
        meta["bold"] = True
    if run.italic:
        meta["italic"] = True
    if run.underlined:
        meta["underlined"] = True
    if run.strikethrough:
        meta["strikethrough"] = True
    return meta


def _collect_links(text: str, runs: list[ParsedAttributeRun]) -> list[dict]:
    links: list[dict] = []
    offset = 0
    previous_link: str | None = None
    for run in runs:
        if run.length <= 0:
            continue
        # run.length is in UTF-16 code units, not Python characters.
        end = advance_utf16(text, offset, run.length)
        segment = text[offset:end]
        # A link whose words carry different formatting arrives as several
        # runs. Within a paragraph they are one link, with the metadata that
        # all of its runs share.
        continues_link = bool(run.link) and run.link == previous_link and text[offset - 1] != "\n"
        offset = end
        previous_link = run.link
        if not run.link:
            continue
        metadata = _link_metadata(run)
        if continues_link:
            entry = links[-1]
            entry["text"] += segment.replace(ATTACHMENT_CHAR, "")
            for key in [key for key in entry if key not in ("url", "text")]:
                if metadata.get(key) != entry[key]:
                    del entry[key]
            continue
        entry = {"url": run.link, "text": segment.replace(ATTACHMENT_CHAR, "")}
        entry.update(metadata)
        links.append(entry)
    return links


def _runs_covering_text(text: str, runs: list[ParsedAttributeRun]) -> list[tuple[str, ParsedAttributeRun | None]]:
    if not runs:
        return [(text, None)]

    segments: list[tuple[str, ParsedAttributeRun | None]] = []
    offset = 0
    for run in runs:
        if run.length <= 0:
            continue
        # run.length is in UTF-16 code units (NSAttributedString convention);
        # emoji outside the BMP count as 2 units but one Python character.
        end = advance_utf16(text, offset, run.length)
        if offset < end:
            segments.append((text[offset:end], run))
        offset = end

    if offset < len(text):
        segments.append((text[offset:], None))
    return segments


def _run_format_dict(run: ParsedAttributeRun | None, segment_text: str) -> dict:
    has_attachment_marker = ATTACHMENT_CHAR in segment_text
    cleaned = segment_text.replace(ATTACHMENT_CHAR, "[attachment]").replace(SOFT_LINE_BREAK, "\n")
    fmt: dict = {"text": cleaned}
    if has_attachment_marker:
        # Preserve the marker's provenance. A user can type the literal text
        # ``[attachment]`` in a note, so renderers must not infer that the
        # bracketed spelling represents Apple's U+FFFC attachment glyph.
        fmt["attachmentMarker"] = True
    if not run:
        return fmt
    if run.bold:
        fmt["bold"] = True
    if run.italic:
        fmt["italic"] = True
    if run.underlined:
        fmt["underlined"] = True
    if run.strikethrough:
        fmt["strikethrough"] = True
    if run.link:
        fmt["link"] = run.link
    if run.attachment_id:
        # Keep the inline attachment identity alongside the human-readable
        # marker. Exporters can then place the matching image, drawing, table,
        # or token at its real position instead of appending every attachment
        # at the end of the note.
        fmt["attachmentIdentifier"] = run.attachment_id
    if run.attachment_uti:
        fmt["attachmentUti"] = run.attachment_uti
    if run.highlight:
        fmt["highlight"] = run.highlight
    if run.color:
        fmt["color"] = run.color
    if run.superscript is not None:
        fmt["superscript"] = run.superscript
    if run.font_name:
        fmt["fontName"] = run.font_name
    if run.font_size is not None:
        fmt["fontSize"] = run.font_size
    return fmt


def _token_label(run: ParsedAttributeRun | None, token_labels: dict[str, str] | None) -> str | None:
    """The reader-facing text for an inline token glyph, when the caller knows it."""
    if not token_labels or not run or not run.attachment_id:
        return None
    if not (run.attachment_uti or "").startswith(INLINE_TOKEN_UTI_PREFIX):
        return None
    label = token_labels.get(run.attachment_id.casefold())
    return label if label else None


def _build_blocks(
    text: str,
    runs: list[ParsedAttributeRun],
    token_labels: dict[str, str] | None = None,
    token_links: dict[str, str] | None = None,
) -> list[dict]:
    if text.count("\n") + text.count(SOFT_LINE_BREAK) >= MAX_NOTE_LINES:
        raise ValueError("note body has too many lines")
    blocks: list[dict] = []
    segments = _runs_covering_text(text, runs)

    current_style = "body"
    current_checked: bool | None = None
    # Whether the open paragraph's style came from a run that carries one.
    current_styled = False
    current_alignment = "left"
    current_indent = 0
    current_block_quote = False
    current_lines: list[str] = []
    current_runs: list[dict] = []
    current_line_breaks_before = 0
    pending_line_breaks = 0

    def flush_line() -> None:
        nonlocal current_lines, current_runs
        # One paragraph is one block; a soft line break is a "\n" inside its text.
        line_text = "".join(current_lines).rstrip("\n").replace(SOFT_LINE_BREAK, "\n")
        if line_text.strip("\n") or current_style != "body":
            block: dict = {
                "style": current_style,
                "text": line_text,
                "lineBreaksBefore": 0 if not blocks else current_line_breaks_before,
                "alignment": current_alignment,
                "indent": current_indent,
                "blockQuote": current_block_quote,
            }
            if current_style == "checklist":
                block["checked"] = bool(current_checked)
            if current_runs:
                block["runs"] = current_runs
            blocks.append(block)
        current_lines = []
        current_runs = []

    def _apply_run_state(run: ParsedAttributeRun | None, style: str, checked: bool | None) -> None:
        nonlocal current_style, current_checked, current_styled
        nonlocal current_alignment, current_indent, current_block_quote
        styled = bool(run and run.has_paragraph_style)
        if current_lines and (current_styled or not styled):
            # A paragraph keeps the style and paragraph-level properties of its
            # first run that carries a paragraph style; a later run never
            # splits or restyles it. The paragraph terminator often belongs to
            # a different run -- a bare "\n" from a writer that styles only
            # paragraph text, or (after a block-level edit) the following
            # paragraph's styled newline -- and an inline token glyph (hashtag,
            # mention, link chip) carries no paragraph style at all. Letting
            # them restyle the paragraph split one line into several blocks,
            # stripped blockQuote, or added an empty list row.
            return
        # A paragraph that opened with unstyled runs (a leading chip) takes its
        # style from the first run that carries one.
        current_style = style
        current_checked = checked
        current_styled = styled
        if run:
            current_alignment = run.alignment
            current_indent = run.indent
            current_block_quote = run.block_quote

    for segment_text, run in segments:
        style_type = run.style_type if run else None
        style = _style_name(style_type)
        checked = run.checklist_done if run and style == "checklist" else None
        label = _token_label(run, token_labels)
        if label is not None:
            # A hashtag or mention glyph reads as its text, not as "[attachment]".
            segment_text = segment_text.replace(ATTACHMENT_CHAR, label)

        parts = segment_text.split("\n")
        for index, part in enumerate(parts):
            if index > 0:
                flush_line()
                _apply_run_state(run, style, checked)
            if part or index == 0:
                _apply_run_state(run, style, checked)
                if not current_lines:
                    current_line_breaks_before = 0 if not blocks else pending_line_breaks
                    # An attribute run may begin on the second newline of a
                    # blank-line sequence. Empty body lines are not emitted as
                    # blocks, so keep their pending break count until actual
                    # content starts. Styled empty paragraphs are emitted and
                    # therefore begin a real block here.
                    if part or current_style != "body":
                        pending_line_breaks = 0
                current_lines.append(part)
                if part:
                    run_format = _run_format_dict(run, part)
                    if label is not None:
                        run_format["attachmentMarker"] = True
                        # A link chip also carries the address it opens.
                        target = (token_links or {}).get(run.attachment_id.casefold())
                        if target:
                            run_format["link"] = target
                    current_runs.append(run_format)
            if index < len(parts) - 1:
                current_lines.append("\n")
                pending_line_breaks += 1

    if current_lines:
        flush_line()

    if not blocks and text:
        blocks.append(
            {
                "style": "body",
                "text": text.replace(ATTACHMENT_CHAR, "").strip(),
                "lineBreaksBefore": 0,
                "alignment": "left",
                "indent": 0,
                "blockQuote": False,
            }
        )

    return blocks


def split_edge_whitespace(text: str) -> tuple[str, str, str]:
    """Split ``text`` into leading whitespace, core, and trailing whitespace.

    Inline markers wrap only the core: CommonMark reads ``**Deadline: **``
    literally, because a closing ``**`` may not follow whitespace.
    """
    core = text.strip()
    if not core:
        return text, "", ""
    start = len(text) - len(text.lstrip())
    return text[:start], core, text[start + len(core) :]


def _inline_markdown(text: str, run: ParsedAttributeRun | None) -> str:
    """Render one run's formatting; links are applied per group of runs."""
    cleaned = text.replace(ATTACHMENT_CHAR, "[attachment]")
    if not run:
        return cleaned
    lead, result, trail = split_edge_whitespace(cleaned)
    if not result:
        return cleaned

    if run.superscript == 1:
        result = f"<sup>{result}</sup>"
    elif run.superscript == -1:
        result = f"<sub>{result}</sub>"
    if run.highlight:
        result = f"=={result}=="
    if run.strikethrough:
        result = f"~~{result}~~"
    if run.underlined:
        result = f"<u>{result}</u>"
    if run.bold and run.italic:
        result = f"***{result}***"
    elif run.bold:
        result = f"**{result}**"
    elif run.italic:
        result = f"*{result}*"
    return f"{lead}{result}{trail}"


def _render_block_inline(block: dict) -> str:
    runs = block.get("runs")
    if runs:
        parts: list[str] = []
        # Consecutive runs that share a link are one link, even when its words
        # carry different formatting ("[**iOS 26** review](url)").
        for link, group in groupby(runs, key=lambda run_info: run_info.get("link")):
            inner = "".join(
                _inline_markdown(
                    run_info.get("text", ""),
                    ParsedAttributeRun(
                        bold=bool(run_info.get("bold")),
                        italic=bool(run_info.get("italic")),
                        underlined=bool(run_info.get("underlined")),
                        strikethrough=bool(run_info.get("strikethrough")),
                        highlight=run_info.get("highlight"),
                        superscript=run_info.get("superscript"),
                    ),
                )
                for run_info in group
            )
            lead, core, trail = split_edge_whitespace(inner)
            parts.append(f"{lead}[{core}]({link}){trail}" if link and core else inner)
        return "".join(parts)
    return block.get("text", "")


def _indent_prefix(indent: object) -> str:
    """Indentation for a paragraph, heading, or code fence outside a list.

    Markdown has no paragraph indentation, and four leading spaces start an
    indented code block, so an indented paragraph keeps one level at most.
    """
    return "  " if bounded_paragraph_indent(indent) else ""


def _is_divider_block(block: dict) -> bool:
    """A paragraph that is exactly one divider inline-attachment glyph."""
    runs = block.get("runs") or []
    remainder = str(block.get("text") or "").replace(ATTACHMENT_CHAR, "").strip()
    return len(runs) == 1 and runs[0].get("attachmentUti") == DIVIDER_UTI and not remainder


def _is_code_block(block: object) -> bool:
    return isinstance(block, dict) and (block.get("type") or block.get("style")) in ("monospaced", "code")


def _code_block_runs(block: dict) -> list:
    text = block.get("text")
    return list(block.get("runs") or ([{"text": str(text)}] if text else []))


def merge_code_blocks(blocks: list) -> list:
    """Join consecutive monospaced paragraphs into one code block for rendering.

    Notes stores each line of a code block as its own monospaced paragraph, so
    fencing each paragraph would split one block into many. Lines with the same
    indent and quote state are joined with a line feed. A body-style blank line
    between two code blocks (two line breaks after a non-empty line) keeps them
    apart. The input blocks are not modified.
    """
    merged: list = []
    previous: dict | None = None
    for block in blocks:
        if not _is_code_block(block):
            merged.append(block)
            previous = None
            continue
        breaks = block.get("lineBreaksBefore")
        continues = (
            previous is not None
            and bounded_paragraph_indent(previous.get("indent")) == bounded_paragraph_indent(block.get("indent"))
            and bool(previous.get("blockQuote")) == bool(block.get("blockQuote"))
            and (
                not isinstance(breaks, int)
                or breaks <= 1
                or not previous.get("text")
                or not block.get("text")
            )
        )
        if continues:
            head = merged[-1]
            if head.get("runs") or block.get("runs"):
                head["runs"] = [*_code_block_runs(head), {"text": "\n"}, *_code_block_runs(block)]
            head["text"] = f"{head.get('text') or ''}\n{block.get('text') or ''}"
        else:
            merged.append(dict(block))
        previous = block
    return merged


def code_fence(code: str) -> str:
    """A backtick fence longer than any backtick run inside ``code``."""
    longest = max((len(run) for run in re.findall(r"`+", code)), default=0)
    return "`" * max(3, longest + 1)


def _starts_with_token_label(block: dict) -> bool:
    runs = block.get("runs") or []
    first = runs[0] if runs else None
    return bool(first and first.get("attachmentMarker") and not str(first.get("text") or "").startswith("["))


def _block_to_markdown_line(block: dict, number: int = 1, prefix: str | None = None) -> str:
    style = block.get("style", "body")
    if _is_divider_block(block):
        return "---"
    body = _render_block_inline(block)
    block_quote = block.get("blockQuote", False)
    if prefix is None:
        prefix = _indent_prefix(block.get("indent", 0))

    if style == "monospaced":
        # Code is literal: bold markers or a link around an auto-detected URL
        # would show inside the fence as part of the code.
        runs = block.get("runs")
        code = "".join(str(run.get("text") or "") for run in runs) if runs else str(block.get("text") or "")
        fence = code_fence(code)
        return f"{prefix}{fence}\n{code}\n{prefix}{fence}"

    # A soft line break is a Markdown hard break at the paragraph's own text
    # column. A Markdown heading is one line, so there it becomes a space.
    body = body.strip("\n")
    if style in ("title", "heading", "subheading"):
        body = body.replace("\n", " ")
    marker = len(f"{number}. ") if style == "numbered" else 2 if style in LIST_STYLES else 0
    body = body.replace("\n", "  \n" + prefix + " " * marker)

    if style == "title":
        line = f"{prefix}# {body}"
    elif style == "heading":
        line = f"{prefix}## {body}"
    elif style == "subheading":
        line = f"{prefix}### {body}"
    elif style == "checklist":
        mark = "x" if block.get("checked") else " "
        line = f"{prefix}- [{mark}] {body}"
    elif style == "bulleted":
        line = f"{prefix}- {body}"
    elif style == "dashed":
        line = f"{prefix}- {body}"
    elif style == "numbered":
        line = f"{prefix}{number}. {body}"
    else:
        if body.startswith("#") and _starts_with_token_label(block):
            body = "\\" + body  # a leading hashtag label must not read as a heading
        line = f"{prefix}{body}" if prefix else body

    if block_quote:
        quoted_lines = []
        for part in line.split("\n"):
            quoted_lines.append(f"> {part}" if part else ">")
        line = "\n".join(quoted_lines)

    return line


def _needs_blank_line_between(prev: dict, curr: dict) -> bool:
    prev_style = prev.get("style", "body")
    curr_style = curr.get("style", "body")
    if prev_style in LIST_STYLES and curr_style == prev_style:
        return False
    if prev_style in LIST_STYLES and curr_style not in LIST_STYLES:
        # Without a blank line, a following paragraph continues the last item.
        return True
    if prev_style == "body" and curr_style == "body":
        return True
    if prev_style in ("title", "heading", "subheading") and curr_style == "body":
        return True
    if prev_style in ("title", "heading", "subheading") and curr_style in ("title", "heading", "subheading"):
        return True
    if prev_style == "monospaced" or curr_style == "monospaced":
        return True
    if prev_style == "body" and curr_style in ("title", "heading", "subheading"):
        return True
    return False


def _render_markdown_blocks(blocks: list[dict]) -> str:
    if not blocks:
        return ""

    lines: list[str] = []
    prev_block: dict | None = None
    # Per list indent level: the latest item's number and marker width. A
    # nested item numbers within its own level and is indented to its parent's
    # text column (three spaces under "1. "), which is where CommonMark nests.
    numbers: list[int] = []
    widths: list[int] = []

    for block in merge_code_blocks(blocks):
        if prev_block is not None and _needs_blank_line_between(prev_block, block):
            if lines and lines[-1] != "":
                lines.append("")

        style = block.get("style")
        number = 1
        prefix = None
        if style in LIST_STYLES and not _is_divider_block(block):
            level = bounded_paragraph_indent(block.get("indent"))
            del numbers[level + 1 :], widths[level + 1 :]
            while len(numbers) <= level:
                numbers.append(0)
                widths.append(2)
            prefix = " " * sum(widths[:level])
            numbers[level] = numbers[level] + 1 if style == "numbered" else 0
            number = numbers[level]
            widths[level] = len(f"{number}. ") if style == "numbered" else 2
        else:
            numbers.clear()
            widths.clear()

        line = _block_to_markdown_line(block, number, prefix)
        if line:
            lines.append(line)
        else:
            lines.append("")
        prev_block = block

    return "\n".join(lines).strip("\n")


def _safe_gunzip(blob: bytes) -> bytes:
    """Decompress gzip data with a hard output cap to resist zip bombs.

    Falls back to the raw bytes when the payload is not gzip. Raises ValueError
    if a gzip stream would expand past MAX_DECODED_BYTES.
    """
    if len(blob) < 2 or blob[0] != 0x1F or blob[1] != 0x8B:
        if len(blob) > MAX_DECODED_BYTES:
            raise ValueError("note payload exceeds maximum decoded size")
        return blob
    decompressor = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    out = decompressor.decompress(blob, MAX_DECODED_BYTES + 1)
    if len(out) > MAX_DECODED_BYTES or decompressor.unconsumed_tail:
        raise ValueError("note payload exceeds maximum decoded size")
    if not decompressor.eof:
        raise ValueError("note payload is not a complete gzip stream")
    # Bounded decompression delivered the complete stream; flush(length) would
    # only allocate an unnecessary initial buffer, not enforce an output cap.
    return out


def decode_note(
    blob: bytes | None,
    token_labels: dict[str, str] | None = None,
    token_links: dict[str, str] | None = None,
) -> DecodedNote:
    """Decode a note body.

    ``token_labels`` maps an inline token attachment identifier (case-folded)
    to the text a reader should see in its place, such as ``#tag`` for a
    hashtag, ``@name`` for a mention, or the target's title for a note-link
    chip. Without it, every attachment glyph renders as ``[attachment]``.
    ``token_links`` maps a labeled link chip's identifier to its address,
    which becomes the run's ``link``.

    A body that cannot be decoded, or exceeds ``MAX_DECODED_BYTES`` or
    ``MAX_NOTE_LINES``, returns an empty note with ``decode_failed`` set.
    """
    if not blob:
        return _empty_note()
    try:
        raw = _safe_gunzip(blob)

        note_blob = _note_blob_from_payload(raw)
        if note_blob is None:
            return _empty_note()

        soft_text, runs = _extract_note_text_and_runs(note_blob)
        if not soft_text:
            return _empty_note()
        text = soft_text.replace(SOFT_LINE_BREAK, "\n")

        plain_text = _plain_text_from_raw(text)
        attachment_ids, utis = _collect_attachment_metadata(runs)
        token_runs = _collect_token_runs(text, runs)
        links = _collect_links(text, runs)
        blocks = _build_blocks(soft_text, runs, token_labels, token_links)
        markdown = _render_markdown_blocks(blocks)

        return DecodedNote(
            text=text,
            plain_text=plain_text,
            blocks=blocks,
            links=links,
            attachment_identifiers=attachment_ids,
            utis=utis,
            markdown=markdown,
            token_runs=token_runs,
        )
    except Exception:
        return _empty_note(decode_failed=True)
