"""Round-trip tests for table_decode using a synthetic MergableDataProto encoder.

Field-number assumptions (from apple_cloud_notes_parser proto/notestore.proto;
not live-verified against Notes DB):
- MergableDataProto.mergable_data_object = 2
- MergableDataObject.version = 2, mergeable_data_object_data = 3
- MergeableDataObjectData: entry = 3, key_item = 4, type_item = 5, uuid_item = 6
- MergeableDataObjectEntry: dictionary = 6, note = 10, custom_map = 13, ordered_set = 16
- MergeableDataObjectMap: type = 1, map_entry = 3
- MapEntry: key = 1, value (ObjectID) = 2
- ObjectID: unsigned_integer_value = 2, string_value = 4, object_index = 6
- OrderedSet: ordering = 1, elements = 2
- OrderedSetOrdering: array = 1, contents = 2
- OrderedSetOrderingArray: contents (Note) = 1, attachment = 2
- OrderedSetOrderingArrayAttachment: index = 1, uuid = 2
- Dictionary.element = 1; DictionaryElement key/value = 1/2
"""

from __future__ import annotations

import gzip
import uuid


from tests.proto_builders import (
    encode_bytes_field,
    encode_string_field,
    encode_varint_field,
)
from notesctl.table_decode import decode_table, table_to_markdown

# --- Synthetic encoder (mirrors documented wire format) ---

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
    "com.apple.notes.ICTable",
]

TYPE_NSUUID = 2
TYPE_ICTABLE = 9
KEY_UUID_INDEX = 4
KEY_CR_ROWS = 3
KEY_CR_COLUMNS = 5
KEY_CELL_COLUMNS = 6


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
    return _custom_map(
        TYPE_NSUUID,
        [(KEY_UUID_INDEX, _object_id(unsigned_integer_value=uuid_index))],
    )


def _note_entry(text: str) -> bytes:
    return encode_bytes_field(10, encode_string_field(2, text))


def _dictionary_entry(key_oid: bytes, val_oid: bytes) -> bytes:
    return encode_bytes_field(1, encode_bytes_field(1, key_oid) + encode_bytes_field(2, val_oid))


def _dictionary(elements: list[tuple[bytes, bytes]]) -> bytes:
    inner = b"".join(_dictionary_entry(k, v) for k, v in elements)
    return encode_bytes_field(6, inner)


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
    """Build MergableDataProto bytes for a rectangular table of plain-text cells."""
    row_count = len(cells)
    col_count = len(cells[0]) if cells else 0
    if row_count == 0 or col_count == 0:
        raise ValueError("cells must be non-empty")

    for row in cells:
        if len(row) != col_count:
            raise ValueError("all rows must have the same length")

    row_uuids = [uuid.uuid4().bytes for _ in range(row_count)]
    col_uuids = [uuid.uuid4().bytes for _ in range(col_count)]
    uuid_items = row_uuids + col_uuids

    objects: list[bytes] = []

    # NSUUID refs for rows and columns (indices assigned below)
    row_ref_indices = [len(objects) + i for i in range(row_count)]
    col_ref_indices = [len(objects) + row_count + i for i in range(col_count)]
    for i in range(row_count):
        objects.append(_nsuuid_entry(i))
    for i in range(col_count):
        objects.append(_nsuuid_entry(row_count + i))

    # Cell notes laid out column-major: one dict per column
    cell_note_indices: list[list[int]] = []
    for c in range(col_count):
        col_cells: list[int] = []
        for r in range(row_count):
            col_cells.append(len(objects))
            objects.append(_note_entry(cells[r][c]))
        cell_note_indices.append(col_cells)

    # Column cell dictionaries
    col_dict_indices: list[int] = []
    for c in range(col_count):
        elements = [
            (_object_id(object_index=row_ref_indices[r]), _object_id(object_index=cell_note_indices[c][r]))
            for r in range(row_count)
        ]
        col_dict_indices.append(len(objects))
        objects.append(_dictionary(elements))

    # crRows / crColumns ordered sets
    cr_rows_idx = len(objects)
    objects.append(_ordered_set([(i, row_uuids[i]) for i in range(row_count)]))
    cr_columns_idx = len(objects)
    objects.append(_ordered_set([(i, col_uuids[i]) for i in range(col_count)]))

    # cellColumns dictionary
    cell_columns_elements = [
        (_object_id(object_index=col_ref_indices[c]), _object_id(object_index=col_dict_indices[c]))
        for c in range(col_count)
    ]
    cell_columns_idx = len(objects)
    objects.append(_dictionary(cell_columns_elements))

    # Root ICTable map (appended last; indices above are stable)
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
    for t in TYPE_ITEMS:
        data_parts.append(encode_string_field(5, t))
    for u in uuid_items:
        data_parts.append(encode_bytes_field(6, u))

    data_blob = b"".join(data_parts)
    mergable_object = encode_varint_field(2, 1) + encode_bytes_field(3, data_blob)
    return encode_bytes_field(2, mergable_object)


def _gz(data: bytes) -> bytes:
    return gzip.compress(data)


# --- Tests ---


def test_decode_table_none_and_invalid():
    assert decode_table(None) is None
    assert decode_table(b"") is None
    assert decode_table(b"not-a-protobuf") is None
    assert decode_table(b"\x1f\x8b\x08\x00" + b"bad") is None


def test_round_trip_2x2():
    cells = [["A1", "B1"], ["A2", "B2"]]
    blob = _build_table_proto(cells)
    result = decode_table(blob)
    assert result == {"rows": cells, "rowCount": 2, "columnCount": 2}


def test_round_trip_gzipped():
    cells = [["Header A", "Header B"], ["1", "2"], ["3", "4"]]
    blob = _gz(_build_table_proto(cells))
    result = decode_table(blob)
    assert result == {"rows": cells, "rowCount": 3, "columnCount": 2}


def test_round_trip_sparse_cells():
    cells = [["only", ""], ["", ""]]
    blob = _build_table_proto(cells)
    result = decode_table(blob)
    assert result is not None
    assert result["rows"] == cells
    assert result["rowCount"] == 2
    assert result["columnCount"] == 2


def test_table_to_markdown_empty():
    assert table_to_markdown({}) == ""
    assert table_to_markdown({"rows": []}) == ""


def test_table_to_markdown_gfm():
    table = {
        "rows": [["Name", "Score"], ["Alice", "10"], ["Bob", "8"]],
        "rowCount": 3,
        "columnCount": 2,
    }
    md = table_to_markdown(table)
    assert md == (
        "| Name | Score |\n"
        "| --- | --- |\n"
        "| Alice | 10 |\n"
        "| Bob | 8 |"
    )


def test_table_to_markdown_escapes_pipes():
    table = {"rows": [["a|b", "ok"]], "rowCount": 1, "columnCount": 2}
    md = table_to_markdown(table)
    assert r"a\|b" in md


def test_round_trip_then_markdown():
    cells = [["Col1", "Col2"], ["x", "y"]]
    result = decode_table(_build_table_proto(cells))
    assert result is not None
    md = table_to_markdown(result)
    assert "Col1" in md
    assert "| x | y |" in md
