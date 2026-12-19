"""Build synthetic Apple Notes protobuf payloads for the test suite.

NotesCTL only decodes these formats; it writes notes through Notes itself. The
encoders here exist so tests can feed the real decoders (``notes_proto``,
``table_decode``) a note body or table without a Notes library.
"""

from __future__ import annotations

import gzip
import struct
import uuid

from notesctl.notes_proto import (
    ParsedAttributeRun,
    _extract_note_text_and_runs,
    _note_blob_from_payload,
    _safe_gunzip,
)
from notesctl.table_decode import (
    ICTABLE_TYPE,
    MAX_TABLE_CELLS,
    MAX_TABLE_DIMENSION,
    _table_dimensions_allowed,
)


def encode_varint(value: int) -> bytes:
    out = bytearray()
    unsigned = value & ((1 << 64) - 1)
    while True:
        byte = unsigned & 0x7F
        unsigned >>= 7
        if unsigned:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def encode_tag(field_number: int, wire_type: int) -> bytes:
    return encode_varint((field_number << 3) | wire_type)


def encode_bytes_field(field_number: int, value: bytes) -> bytes:
    return encode_tag(field_number, 2) + encode_varint(len(value)) + value


def encode_string_field(field_number: int, value: str) -> bytes:
    return encode_bytes_field(field_number, value.encode("utf-8"))


def encode_varint_field(field_number: int, value: int) -> bytes:
    return encode_tag(field_number, 0) + encode_varint(value)


def encode_fixed32_field(field_number: int, value: float) -> bytes:
    return encode_tag(field_number, 5) + struct.pack("<f", value)


def build_color_message(
    *,
    red: float = 0.0,
    green: float = 0.0,
    blue: float = 0.0,
    alpha: float | None = None,
) -> bytes:
    parts = [
        encode_fixed32_field(1, red),
        encode_fixed32_field(2, green),
        encode_fixed32_field(3, blue),
    ]
    if alpha is not None:
        parts.append(encode_fixed32_field(4, alpha))
    return b"".join(parts)


def build_paragraph_style(
    *,
    style_type: int | None = None,
    alignment: int | None = None,
    indent: int | None = None,
    block_quote: bool | None = None,
    checklist_done: bool | None = None,
    checklist_uuid: bytes | None = None,
    section_uuid: bytes | None = None,
) -> bytes:
    parts: list[bytes] = []
    if style_type is not None:
        parts.append(encode_varint_field(1, style_type))
    if alignment is not None:
        parts.append(encode_varint_field(2, alignment))
    if indent is not None:
        parts.append(encode_varint_field(4, indent))
    if block_quote:
        parts.append(encode_varint_field(8, 1))
    if checklist_done is not None:
        checklist = encode_bytes_field(1, checklist_uuid or b"\x00" * 16)
        checklist += encode_varint_field(2, 1 if checklist_done else 0)
        parts.append(encode_bytes_field(5, checklist))
    if section_uuid is not None:
        parts.append(encode_bytes_field(9, section_uuid))
    return b"".join(parts)


def build_font(
    *,
    name: str | None = None,
    point_size: float | None = None,
    bold: bool = False,
    italic: bool = False,
) -> bytes:
    parts: list[bytes] = []
    if name is not None:
        parts.append(encode_string_field(1, name))
    if point_size is not None:
        parts.append(encode_fixed32_field(2, point_size))
    if bold or italic:
        hints = 3 if bold and italic else (1 if bold else 2)
        parts.append(encode_varint_field(3, hints))
    return b"".join(parts)


def build_note_store_proto(note_text: str, attribute_runs: list[bytes]) -> bytes:
    """Build a valid NoteStoreProto payload from text and attribute runs."""
    note_parts = [encode_string_field(2, note_text)]
    for run_blob in attribute_runs:
        note_parts.append(encode_bytes_field(5, run_blob))
    note = b"".join(note_parts)
    document = encode_varint_field(2, 1) + encode_bytes_field(3, note)
    return encode_bytes_field(2, document)


def build_attribute_run(
    length: int,
    *,
    style_type: int | None = None,
    alignment: int | None = None,
    indent: int | None = None,
    block_quote: bool | None = None,
    checklist_done: bool | None = None,
    checklist_uuid: bytes | None = None,
    bold: bool = False,
    italic: bool = False,
    font_name: str | None = None,
    font_size: float | None = None,
    underlined: bool = False,
    strikethrough: bool = False,
    superscript: int | None = None,
    color: bytes | None = None,
    highlight: int | None = None,
    link: str | None = None,
    attachment_id: str | None = None,
    attachment_uti: str | None = None,
    section_uuid: bytes | None = None,
) -> bytes:
    parts = [encode_varint_field(1, length)]
    style_fields = build_paragraph_style(
        style_type=style_type,
        alignment=alignment,
        indent=indent,
        block_quote=block_quote,
        checklist_done=checklist_done,
        checklist_uuid=checklist_uuid,
        section_uuid=section_uuid,
    )
    if style_fields:
        parts.append(encode_bytes_field(2, style_fields))
    font_fields = build_font(name=font_name, point_size=font_size, bold=bold, italic=italic)
    if font_fields:
        parts.append(encode_bytes_field(3, font_fields))
    elif bold or italic:
        hints = 3 if bold and italic else (1 if bold else 2)
        parts.append(encode_varint_field(5, hints))
    if underlined:
        parts.append(encode_varint_field(6, 1))
    if strikethrough:
        parts.append(encode_varint_field(7, 1))
    if superscript is not None:
        parts.append(encode_varint_field(8, superscript))
    if link:
        parts.append(encode_string_field(9, link))
    if color is not None:
        parts.append(encode_bytes_field(10, color))
    if attachment_id or attachment_uti:
        att_parts: list[bytes] = []
        if attachment_id:
            att_parts.append(encode_string_field(1, attachment_id))
        if attachment_uti:
            att_parts.append(encode_string_field(2, attachment_uti))
        parts.append(encode_bytes_field(12, b"".join(att_parts)))
    if highlight is not None:
        parts.append(encode_varint_field(14, highlight))
    return b"".join(parts)


def decode_note_runs(blob: bytes | None) -> tuple[str, list[ParsedAttributeRun]]:
    """Return the raw note text and its parsed attribute runs.

    Unlike :func:`decode_note` (which builds a lossy, presentation-oriented
    view), this preserves the exact per-run attributes — style, checklist done
    bit, link, highlight, formatting, and attachment identifiers — so callers
    can re-encode a note without dropping inline attributes on the next edit.
    """
    if not blob:
        return "", []
    try:
        raw = _safe_gunzip(blob)
        note_blob = _note_blob_from_payload(raw)
        if note_blob is None:
            return "", []
        return _extract_note_text_and_runs(note_blob)
    except (ValueError, OSError):
        return "", []


KEY_ITEMS = [
    "identity",
    "crTableColumnDirection",
    "self",
    "crRows",
    "UUIDIndex",
    "crColumns",
    "cellColumns",
]
TYPE_ITEMS = [
    "com.apple.CRDT.NSNumber",
    "com.apple.CRDT.NSString",
    "com.apple.CRDT.NSUUID",
    "com.apple.CRDT.CRTuple",
    "com.apple.CRDT.CRRegisterMultiValueLeast",
    "com.apple.CRDT.CRRegisterMultiValue",
    "com.apple.CRDT.CRTree",
    "com.apple.CRDT.CRTreeNode",
    "com.apple.notes.CRTable",
    ICTABLE_TYPE,
]

TYPE_NSUUID = 2
TYPE_ICTABLE = 9
KEY_UUID_INDEX = 4
KEY_CR_ROWS = 3
KEY_CR_COLUMNS = 5
KEY_CELL_COLUMNS = 6


def encode_table(rows: list[list[str]], *, gzipped: bool = True) -> bytes:
    """Build a minimal MergableDataProto table blob that ``decode_table`` can read.

    This encoder mirrors the documented CRDT table shape used by Notes and is
    intentionally plain-text only.
    """
    if not rows or not all(isinstance(row, list) for row in rows):
        raise ValueError("table rows must be a non-empty list of lists")
    row_count = len(rows)
    col_count = max(len(row) for row in rows)
    if col_count <= 0:
        raise ValueError("table must contain at least one column")
    if not _table_dimensions_allowed(row_count, col_count):
        raise ValueError(
            f"table exceeds safety limit of {MAX_TABLE_DIMENSION} rows/columns "
            f"and {MAX_TABLE_CELLS} cells"
        )
    normalized = [["" if cell is None else str(cell) for cell in row] for row in rows]
    for row in normalized:
        row.extend([""] * (col_count - len(row)))
    raw = _build_table_proto(normalized)
    return gzip.compress(raw) if gzipped else raw


def _object_id(*, object_index: int | None = None, unsigned_integer_value: int | None = None) -> bytes:
    parts: list[bytes] = []
    if unsigned_integer_value is not None:
        parts.append(encode_varint_field(2, unsigned_integer_value))
    if object_index is not None:
        parts.append(encode_varint_field(6, object_index))
    return b"".join(parts)


def _map_entry(key: int, value: bytes) -> bytes:
    return encode_varint_field(1, key) + encode_bytes_field(2, value)


def _custom_map(type_index: int, entries: list[tuple[int, bytes]]) -> bytes:
    inner = encode_varint_field(1, type_index)
    for key, value in entries:
        inner += encode_bytes_field(3, _map_entry(key, value))
    return encode_bytes_field(13, inner)


def _nsuuid_entry(uuid_index: int) -> bytes:
    return _custom_map(TYPE_NSUUID, [(KEY_UUID_INDEX, _object_id(unsigned_integer_value=uuid_index))])


def _note_entry(text: str) -> bytes:
    return encode_bytes_field(10, encode_string_field(2, text))


def _dictionary_entry(key_oid: bytes, val_oid: bytes) -> bytes:
    return encode_bytes_field(1, encode_bytes_field(1, key_oid) + encode_bytes_field(2, val_oid))


def _dictionary(elements: list[tuple[bytes, bytes]]) -> bytes:
    return encode_bytes_field(6, b"".join(_dictionary_entry(k, v) for k, v in elements))


def _ordered_set(attachments: list[tuple[int, bytes]]) -> bytes:
    note_text = "\ufffc" * len(attachments)
    note_blob = encode_string_field(2, note_text)
    for _ in attachments:
        note_blob += encode_bytes_field(5, encode_varint_field(1, 1))
    array = encode_bytes_field(1, note_blob)
    for index, uid in attachments:
        att = encode_varint_field(1, index) + encode_bytes_field(2, uid)
        array += encode_bytes_field(2, att)
    ordering = encode_bytes_field(1, array) + encode_bytes_field(2, b"")
    return encode_bytes_field(16, encode_bytes_field(1, ordering))


def _build_table_proto(cells: list[list[str]]) -> bytes:
    row_count = len(cells)
    col_count = len(cells[0]) if cells else 0
    if row_count == 0 or col_count == 0:
        raise ValueError("cells must be non-empty")
    if any(len(row) != col_count for row in cells):
        raise ValueError("all rows must have the same length")
    if not _table_dimensions_allowed(row_count, col_count):
        raise ValueError(
            f"table exceeds safety limit of {MAX_TABLE_DIMENSION} rows/columns "
            f"and {MAX_TABLE_CELLS} cells"
        )

    row_uuids = [uuid.uuid4().bytes for _ in range(row_count)]
    col_uuids = [uuid.uuid4().bytes for _ in range(col_count)]
    uuid_items = row_uuids + col_uuids
    objects: list[bytes] = []

    row_ref_indices = [len(objects) + i for i in range(row_count)]
    col_ref_indices = [len(objects) + row_count + i for i in range(col_count)]
    for i in range(row_count):
        objects.append(_nsuuid_entry(i))
    for i in range(col_count):
        objects.append(_nsuuid_entry(row_count + i))

    cell_note_indices: list[list[int]] = []
    for c in range(col_count):
        col_cells: list[int] = []
        for r in range(row_count):
            col_cells.append(len(objects))
            objects.append(_note_entry(cells[r][c]))
        cell_note_indices.append(col_cells)

    col_dict_indices: list[int] = []
    for c in range(col_count):
        elements = [
            (_object_id(object_index=row_ref_indices[r]), _object_id(object_index=cell_note_indices[c][r]))
            for r in range(row_count)
        ]
        col_dict_indices.append(len(objects))
        objects.append(_dictionary(elements))

    cr_rows_idx = len(objects)
    objects.append(_ordered_set([(i, row_uuids[i]) for i in range(row_count)]))
    cr_columns_idx = len(objects)
    objects.append(_ordered_set([(i, col_uuids[i]) for i in range(col_count)]))

    cell_columns_idx = len(objects)
    objects.append(
        _dictionary(
            [
                (_object_id(object_index=col_ref_indices[c]), _object_id(object_index=col_dict_indices[c]))
                for c in range(col_count)
            ]
        )
    )

    objects.append(
        _custom_map(
            TYPE_ICTABLE,
            [
                (KEY_CR_ROWS, _object_id(object_index=cr_rows_idx)),
                (KEY_CR_COLUMNS, _object_id(object_index=cr_columns_idx)),
                (KEY_CELL_COLUMNS, _object_id(object_index=cell_columns_idx)),
            ],
        )
    )

    data_parts: list[bytes] = [encode_bytes_field(3, obj) for obj in objects]
    for key in KEY_ITEMS:
        data_parts.append(encode_string_field(4, key))
    for item_type in TYPE_ITEMS:
        data_parts.append(encode_string_field(5, item_type))
    for uid in uuid_items:
        data_parts.append(encode_bytes_field(6, uid))
    data_blob = b"".join(data_parts)
    mergable_object = encode_varint_field(2, 1) + encode_bytes_field(3, data_blob)
    return encode_bytes_field(2, mergable_object)
